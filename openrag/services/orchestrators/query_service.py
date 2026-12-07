"""QueryService — RAG orchestration (Phase 8C.2).

Rebuilt from ``components/pipeline.py:RagPipeline`` + ``map_reduce.py``.
The hardest single extraction in Phase 8: query generation, retrieval,
web search, map-reduce, context formatting, system-prompt assembly, and
streaming all lived tangled in ``RagPipeline``.

Two design decisions:

* **Structured output** — the legacy used a LangChain structured-output
  chain for ``SearchQueries`` (query generation) and ``SummarizedChunk``
  (map-reduce). 8H bans LangChain in orchestrators, so QueryService uses
  the injected core ``LLM`` with a
  JSON-instructed prompt + ``response_format=json_object`` and
  ``json.loads`` into the Pydantic model, keeping the legacy fallbacks
  (retry → raw user query; relevancy=False on parse failure).
* **Streaming + citations live here; the router is pure transport.**
  ``chat_stream`` drives the proven
  ``core.utils.source_filtering.stream_with_source_filtering`` (it holds back a lookahead that
  keeps the ``[Sources: N]`` tag from reaching the client, and emits only settled text);
  ``chat`` / ``complete`` return the finalized OpenAI dict with the
  citation-filtered ``extra`` sources. The router only maps the
  partition, builds request-bound source links (``prepare_sources``
  callable — keeps ``request.url_for`` in transport), and wraps
  ``StreamingResponse`` / ``JSONResponse``.

Imports from ``components.*`` (prompt shims) are
allowed during the Phase-8 shim (legacy layer, unchecked by the guard;
no LangChain symbol is imported into this file → 8H clean). ``Chunk`` is
converted to LangChain ``Document`` via ``Chunk.to_langchain()`` at the
boundary so the existing ``format_context`` / source helpers are reused
verbatim (no langchain import in this module).
"""

from __future__ import annotations

import asyncio
import json
import time
import unicodedata
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, NamedTuple

from core.models.preset import PartitionConfig, resolve_partition_chat_llm
from core.models.query import Query, SearchQueries
from core.models.retrieval_trace import (
    ContextualizationTrace,
    ContextualizedSubqueryTrace,
    PromptTrace,
    TemporalFilterTrace,
    TraceError,
)
from core.prompts import (
    SOURCE_SEPARATOR,
    build_casual_response_prompt,
    calendar_anchors,
    describe_source,
    format_context,
    format_web_context,
    message_tokens,
    prepend_system_prompt,
    tool_definition_tokens,
)
from core.retrieval.date_order import order_chunks_by_date
from core.retrieval.trace import (
    TRACE_FILE_SCOPE_KIND_KEY,
    RetrievalDiagnosticsContext,
    RetrievalTraceBuilder,
    canonical_fingerprint,
)
from core.utils.exceptions import ContextWindowExceededError, ValidationError, WorkspaceNotFoundError
from core.utils.logging import get_logger
from core.utils.source_filtering import (
    UPSTREAM_STREAM_FAILURES,
    extract_and_strip_sources_block,
    filter_sources_by_citations,
    stream_with_source_filtering,
)
from core.utils.text import get_num_tokens
from core.utils.web_url import normalize_web_url
from services.inference.runtime import detect_language, get_llm_semaphore
from services.orchestrators.partition_service import PartitionService
from services.orchestrators.prompt_service import ResolvedPrompt

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.llm.llm import LLM
    from services.orchestrators.prompt_service import PromptService
    from services.orchestrators.retrieval_service import RetrievalService
    from services.orchestrators.workspace_service import WorkspaceService

logger = get_logger()

PrepareSources = Callable[[list, list], list]


class CasualMessagePolicy(NamedTuple):
    intent: str
    language: str


CASUAL_MESSAGE_INTENTS: dict[str, CasualMessagePolicy] = {
    "bonjour": CasualMessagePolicy("greeting", "fr"),
    "salut": CasualMessagePolicy("greeting", "fr"),
    "hello": CasualMessagePolicy("greeting", "en"),
    "hey": CasualMessagePolicy("greeting", "en"),
    "comment allez vous": CasualMessagePolicy("greeting", "fr"),
    "how are you": CasualMessagePolicy("greeting", "en"),
    "hey how are you": CasualMessagePolicy("greeting", "en"),
    "comment pouvez vous m aider": CasualMessagePolicy("capability", "fr"),
    "how can you help me": CasualMessagePolicy("capability", "en"),
    "what can you do": CasualMessagePolicy("capability", "en"),
    "merci": CasualMessagePolicy("gratitude", "fr"),
    "thank you": CasualMessagePolicy("gratitude", "en"),
    "thanks": CasualMessagePolicy("gratitude", "en"),
    "au revoir": CasualMessagePolicy("farewell", "fr"),
    "bye": CasualMessagePolicy("farewell", "en"),
}
CASUAL_MESSAGES = frozenset(CASUAL_MESSAGE_INTENTS)
_EMPTY_CASUAL_POLICY = CasualMessagePolicy("empty", "en")


def normalize_casual_message(message: str) -> str:
    """Normalize a complete message for strict casual-message matching."""
    normalized = unicodedata.normalize("NFKC", message).casefold()
    characters: list[str] = []
    for character in normalized:
        category = unicodedata.category(character)
        codepoint = ord(character)
        is_variation_selector = 0xFE00 <= codepoint <= 0xFE0F or 0xE0100 <= codepoint <= 0xE01EF
        if category.startswith("S") or category == "Cf" or is_variation_selector or character == "\u20e3":
            continue
        characters.append(" " if category.startswith("P") else character)
    return " ".join("".join(characters).split())


CASUAL_ACKNOWLEDGEMENTS = frozenset(
    normalize_casual_message(phrase)
    for phrase in (
        "ok",
        "okay",
        "yes",
        "yep",
        "yeah",
        "sure",
        "cool",
        "great",
        "nice",
        "perfect",
        "sounds good",
        "got it",
        "ok thanks",
        "ok thank you",
        "okay thanks",
        "okay thank you",
        "ok merci",
        "okay merci",
        "oui",
        "oui merci",
        "d'accord",
        "d'accord merci",
        "super",
        "super merci",
        "parfait",
        "parfait merci",
    )
)
_THUMB_SKIN_TONES = ("🏻", "🏼", "🏽", "🏾", "🏿")
_THUMBS_UP_REACTIONS = frozenset(
    ("👍", "👍️") + tuple(f"👍{tone}" for tone in _THUMB_SKIN_TONES) + tuple(f"👍️{tone}" for tone in _THUMB_SKIN_TONES)
)


def casual_message_policy(message: str) -> CasualMessagePolicy | None:
    """Return the exact-match casual policy, including empty-input fallback."""
    normalized = normalize_casual_message(message)
    if not normalized:
        return _EMPTY_CASUAL_POLICY
    return CASUAL_MESSAGE_INTENTS.get(normalized)


def _is_thumbs_up_reaction(message: str) -> bool:
    """Recognize the common text and skin-tone forms of a thumbs-up reply."""
    return message.strip() in _THUMBS_UP_REACTIONS


def _acknowledgement_language(messages: list[dict], latest_message: str) -> str:
    """Prefer the last assistant turn's language for very short replies."""
    for message in reversed(messages[:-1]):
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            language = detect_language(content)
            if language:
                return language
    return detect_language(latest_message) or "en"


class ResolvedChatRequest(NamedTuple):
    """The model client and partition settings selected for one API request."""

    llm: LLM
    endpoint_name: str | None
    configs: dict[str, PartitionConfig]


class _PrepareChatResult(NamedTuple):
    """Prepared chat data passed from orchestration to the response methods."""

    payload: dict
    docs: list
    web_results: list
    retrieved_docs: list
    retrieved_web_results: list
    citation_protocol_active: bool
    indexed_attachment_ids: list[str]
    configuration_fingerprint: str
    retry_empty_response: bool = True


_MAP_SYSTEM_PROMPT = """You are an AI assistant specialized in extracting and synthesizing relevant information from text.

Your task:
1. Analyze the provided text in relation to the user's question
2. Extract only the essential information that directly addresses the query
3. Preserve necessary context (key words, project names, dates) so the summary is self-understandable

Respond with a JSON object exactly matching this schema:
{"relevancy": <true|false>, "summary": "<summary text, empty string if not relevant>"}
Set relevancy=false (and summary="") if the text has no relevant content for the query."""

_MAP_USER_PROMPT = """Here is a text:
{content}

From this document, identify and comprehensively summarize the information useful for answering the following question:
{query}"""

# Appended to the contextualizer prompt as a last reminder of the output shape.
# It must leave every rule-driven field open: an earlier version showed
# `"temporal_filters": null` as the only form and models copied it literally,
# so the date rules above it were never applied.
_QUERY_JSON_HINT = (
    "\n\nClassify the complete latest user message conservatively. Retrieval is the default. "
    "Only a message consisting exclusively of a greeting or salutation, gratitude, farewell, or a question about "
    "the assistant's capabilities may skip retrieval. A factual, informational, analytical, ambiguous, or mixed "
    "message must require retrieval, even when it has no question mark or also contains a social phrase. "
    "A brief acknowledgement after a social, wellbeing, or feedback question remains gratitude and may skip "
    "retrieval. It requires retrieval only when it accepts factual, informational, analytical, or document-backed "
    "continuation from the assistant's previous turn. "
    "Respond ONLY with one of these JSON forms: "
    '{"intent": "greeting", "requires_retrieval": false, "query_list": []} for an exclusively casual message '
    "(using gratitude, farewell, or capability instead of greeting when appropriate), or "
    '{"intent": "other", "requires_retrieval": true, '
    '"query_list": [{"query": "<search query>", "temporal_filters": <predicates per the rules above, or null>, '
    '"date_order": <"newest" | "oldest" | null, per the rules above>}]} for everything else. '
    "If uncertain, use intent other and require retrieval."
)


class RAGMODE(Enum):
    SIMPLERAG = "SimpleRag"
    CHATBOTRAG = "ChatBotRag"


class QueryService:
    """End-to-end RAG: query-gen → retrieve (+web) → map-reduce → answer."""

    #: Used when the global ``rag.chat_history_depth`` config is < 1 — see
    #: PartitionService._CHAT_HISTORY_DEPTH_DEFAULT for the matching partition-side clamp.
    _CHAT_HISTORY_DEPTH_DEFAULT = 4

    def __init__(
        self,
        *,
        retrieval_service: RetrievalService,
        llm: LLM,
        config: Settings,
        web_search_service: Any | None,
        workspace_service: WorkspaceService,
        prompt_service: PromptService,
        llm_factory: Callable[[str], LLM] | None = None,
    ) -> None:
        self._retrieval = retrieval_service
        self._llm = llm
        self._llm_factory = llm_factory
        self._web = web_search_service
        self._workspace = workspace_service
        # Prompts resolve request-time (override → default → disk seed) so an
        # admin's edit takes effect on the next chat without a restart.
        self._prompt_service = prompt_service

        # Keep a live reference so per-partition config (resolved into
        # ``config.partitions`` and refreshed on every preset change) can be
        # read at request time, not snapshotted once at startup.
        self._config = config
        self._rag_mode = config.rag.mode
        # RAGConfig.chat_history_depth carries no lower bound, so a deployment may
        # configure it to 0 (or negative). Left unclamped, messages[-0:] would keep
        # the *entire* history instead of none — the opposite of what this depth
        # is meant to limit. Clamp here rather than reject at config-load time so a
        # misconfigured global default degrades safely instead of crashing startup.
        self._default_chat_history_depth = (
            config.rag.chat_history_depth if config.rag.chat_history_depth >= 1 else self._CHAT_HISTORY_DEPTH_DEFAULT
        )
        self._max_contextualized_query_len = config.rag.max_contextualized_query_len

        mr = config.map_reduce
        self._mr_initial = mr.initial_batch_size
        self._mr_expansion = mr.expansion_batch_size
        self._mr_max = mr.max_total_documents

    async def refresh_partition_configs(self) -> None:
        await self._retrieval.refresh_partition_configs()

    def _partition_configs_for_request(self, partitions: list[str] | None) -> dict[str, PartitionConfig]:
        """Capture the partition settings before awaits can refresh the shared cache."""
        if not partitions:
            return {}
        return self._config.partitions.copy()

    def _resolve_chat_history_depth(
        self, partition: list[str] | None, configs: dict[str, PartitionConfig] | None = None
    ) -> int:
        """Effective chat-history depth for this request.

        Honors a partition's configured ``chat_history_depth`` (set via the
        admin API) over the global default. The admin API now requires an
        explicit ``chat_history_depth >= 1`` on create/update (``ge=1`` in
        ``CreatePartitionRequest``/``UpdatePartitionRequest``), and
        ``PartitionService.resolve_partition_row`` normalizes any pre-existing
        row still holding the legacy ``0`` sentinel to the global default
        value before it reaches ``Settings.partitions``. So in practice
        ``cfg.chat_history_depth`` is always >= 1 here; the ``> 0`` filter
        below is kept only as a defensive backstop — it must never reach the
        ``messages[-depth:]`` slice, where ``0`` would select the *entire*
        history rather than none.

        The ``"all"`` sentinel (``openrag-all``) reaches this layer un-expanded
        (retrieval resolves it to concrete partitions downstream) and is a
        cross-partition query with no single owning partition, so it uses the
        global default. A request scoped to one or more named partitions takes
        the largest explicit (>0) value among them.
        """
        if configs is None:
            configs = self._config.partitions
        if partition and "all" not in partition:
            explicit = [
                cfg.chat_history_depth
                for name in partition
                if (cfg := PartitionService.lookup_cached_config(configs, name)) is not None
                and cfg.chat_history_depth > 0
            ]
            if explicit:
                return max(explicit)
        return self._default_chat_history_depth

    def _resolve_top_n(self, partition: list[str] | None, configs: dict[str, PartitionConfig] | None = None) -> int:
        """How many sources this request's prompt takes: the retrieval preset's ``top_n``.

        ``reranker.top_k`` when the preset leaves it unset. Retrieval already
        cuts each group of partitions it retrieves together (one embedder, the
        same retrieval settings) to the group's ``top_n``; this matters for a
        request whose partitions, or ``"all"``, span several groups, whose fused
        results can hold up to the *sum* of them. It takes the largest ``top_n``
        among the partitions, so about one group's worth (in RRF order) reaches
        the prompt.
        """
        default = self._config.reranker.top_k
        if configs is None:
            configs = self._config.partitions
        if partition and configs:
            names = list(configs) if "all" in partition else partition
            top_ns = [
                cfg.retrieval.effective_top_n(default)
                for name in names
                if (cfg := PartitionService.lookup_cached_config(configs, name)) is not None
            ]
            if top_ns:
                return max(top_ns)
        return default

    def _fit_sources(
        self, docs: list, partition: list[str] | None, headroom: int | None, configs: dict[str, PartitionConfig]
    ) -> list[int]:
        """Positions of up to ``top_n`` of *docs*, within the *headroom* the answering model's window leaves.

        Sizes the blocks exactly as ``_documents_context`` renders them, provenance
        line included.

        *headroom* is ``None`` when the window is unknown: only ``top_n`` applies.
        The window comes from the LLM endpoint's context size (admin-set, else
        probed from vLLM, else ``MAX_LLM_CONTEXT_SIZE``), so a too-small value
        there shows up here as fewer sources than ``top_n``: logged, because
        nothing else surfaces it.
        """
        top_n = self._resolve_top_n(partition, configs)
        _, included = format_context(
            [doc.page_content for doc in docs],
            max_context_tokens=headroom,
            length_function=get_num_tokens(),
            max_sources=top_n,
            headers=[describe_source(doc.metadata) for doc in docs],
        )
        if len(included) < min(len(docs), top_n):
            logger.bind(partition=partition, top_n=top_n, presented=len(included), headroom=headroom).info(
                "Sources left out: they don't fit in the answering model's context window"
            )
        return included

    def resolve_chat_request(self, partition: list[str] | None) -> ResolvedChatRequest:
        """Effective LLM for this request — query generation and answering.

        Resolution order:

        1. A partition's configured ``chat_llm`` model endpoint (set
           via the admin API) wins when the request scopes to one or more
           named partitions that agree on a single endpoint. Resolved once per
           request (``chat`` / ``chat_stream`` / ``complete``) and used for
           both the query-contextualization call and the final answer.
           Map-reduce is the exception: its relevancy/summarisation passes
           stay pinned to the static ``self._llm`` (see ``_infer_relevancy``),
           so with a non-env default endpoint a map-reduce request's sub-calls
           run on a different model than its answer, until that post-release
           refactor lands.
        2. Otherwise the **catalog default** endpoint — the ``is_default=True``
           row, exposed by ``llm_factory`` under the ``"default"`` alias and
           resolved fresh per request so promoting a new default endpoint at
           runtime takes effect immediately. This covers a direct/web-only
           request (no partition), the cross-partition ``"all"`` sentinel,
           partitions that set no ``chat_llm``, and partitions whose ``chat_llm``
           endpoints conflict (no single owning partition). Same partition semantics as
           ``_resolve_chat_history_depth``.
        3. The static ``self._llm`` (built from ``settings.llm`` at startup)
           only as a last resort — no endpoint factory is wired (unit tests)
           or the catalog has no default endpoint yet.

        ``chat_llm`` is validated against the endpoint catalog when it is
        assigned (``PartitionService`` rejects an unknown name at create /
        PATCH time), but a stored name can still go stale afterwards — the
        endpoint may be renamed or deleted after assignment — so an
        unresolvable name here must not fail the chat request; it falls
        through to the catalog default with a warning.

        The resolved endpoint name is always logged (at debug), including for
        the default, so "which model answered?" is answerable from the logs.
        """
        configs = self._partition_configs_for_request(partition)
        chat_llm = self._agreed_partition_chat_llm(partition, configs)
        if chat_llm is not None:
            try:
                llm = self._llm_factory(chat_llm)  # factory is not None when chat_llm is set
            except KeyError:
                logger.warning(
                    "Partition chat_llm endpoint not found in the model-endpoint catalog — "
                    "falling back to the default LLM",
                    chat_llm=chat_llm,
                    partitions=partition,
                )
            else:
                logger.bind(chat_llm=chat_llm, partitions=partition).debug(
                    "Answering with the partition's chat_llm endpoint"
                )
                return ResolvedChatRequest(llm, chat_llm, configs)
        llm, endpoint_name = self._default_llm(partition)
        return ResolvedChatRequest(llm, endpoint_name, configs)

    def _agreed_partition_chat_llm(
        self, partition: list[str] | None, configs: dict[str, PartitionConfig]
    ) -> str | None:
        """The single ``chat_llm`` endpoint the request's partitions agree on, else None.

        Returns None — meaning "use the catalog default" — when no endpoint
        factory is wired, the request has no partition or uses the ``"all"``
        sentinel, no named partition sets one, or the named partitions
        name more than one endpoint (a conflict with no single owning partition).

        The shared ``resolve_partition_chat_llm`` also defines the consensus
        rule for retrieval metadata and chat-completions token preflight.
        """
        if self._llm_factory is None:
            return None
        return resolve_partition_chat_llm(partition, configs)

    def _default_llm(self, partition: list[str] | None) -> tuple[LLM, str | None]:
        """The catalog default LLM endpoint (``is_default=True``), resolved fresh.

        Bypassing this and returning the static ``self._llm`` was the bug
        behind "the default chat model is still the one in .env" reports:
        promoting a new default endpoint in the catalog had no effect on the
        default chat path, which stayed pinned to the ``settings.llm`` (env)
        client built at startup. Going through the factory's ``"default"``
        alias — kept in sync with the ``is_default`` row and cache-invalidated
        on every default change — makes the promotion take effect.

        Falls back to the static ``self._llm`` only when no factory is wired
        (unit tests) or the catalog has no default endpoint yet (KeyError).
        """
        if self._llm_factory is not None:
            try:
                llm = self._llm_factory("default")
            except KeyError:
                pass
            else:
                logger.bind(chat_llm=self._default_llm_name(), partitions=partition).debug(
                    "Answering with the default chat_llm endpoint"
                )
                return llm, "default"
        logger.bind(partitions=partition).debug("Answering with the static default LLM (no catalog default endpoint)")
        return self._llm, None

    def _default_llm_name(self) -> str:
        """Real endpoint name behind the catalog ``"default"`` alias, for logging.

        ``ModelEndpointService.load_all`` stores the ``is_default`` row's
        config under both its own name and the ``"default"`` alias (the *same*
        object), so the name is recovered by identity. Returns ``"default"``
        when it can't be resolved (e.g. the alias isn't populated yet)."""
        llms = self._config.models.llm
        default_cfg = llms.get("default")
        if default_cfg is not None:
            for name, cfg in llms.items():
                if name != "default" and cfg is default_cfg:
                    return name
        return "default"

    # ------------------------------------------------------------------
    # Query generation (was RagPipeline.generate_query — no LangChain)
    # ------------------------------------------------------------------

    def _generation_prompt_name(
        self, prompt_type: str, partition: list[str] | None, configs: dict[str, PartitionConfig]
    ) -> str | None:
        """The library prompt this request's partition names for a generation type.

        Honoured only for a single owning partition. Multi-partition and
        ``"all"`` requests use the global default. Returned as the sole candidate name for
        ``PromptService.resolve_prompt`` — a future per-user tier prepends ahead
        of it.
        """
        if not partition or "all" in partition or len(partition) != 1:
            return None
        cfg = PartitionService.lookup_cached_config(configs, partition[0])
        if cfg is None:
            return None
        return getattr(cfg, "generation_prompt_names", {}).get(prompt_type)

    def _retrieval_prompt_name(
        self, field: str, partition: list[str] | None, configs: dict[str, PartitionConfig]
    ) -> str | None:
        """The library prompt this request's partition names on its retrieval
        preset (query-side prompts: query_contextualizer / hyde / multi_query).

        Same single-owning-partition rule as generation prompts; multi-partition
        and ``"all"`` resolve the global default.
        """
        if not partition or "all" in partition or len(partition) != 1:
            return None
        cfg = PartitionService.lookup_cached_config(configs, partition[0])
        if cfg is None:
            return None
        return getattr(getattr(cfg, "retrieval", None), field, None)

    async def generate_query(
        self,
        messages: list[dict],
        llm: LLM | None = None,
        partition: list[str] | None = None,
        trace: RetrievalTraceBuilder | None = None,
        *,
        configs: dict[str, PartitionConfig] | None = None,
    ) -> SearchQueries:
        llm = llm or self._llm
        last_user = _latest_user_query(messages) or (messages[-1].get("content") or "")
        if RAGMODE(self._rag_mode) is RAGMODE.SIMPLERAG:
            queries = SearchQueries(query_list=[Query(query=last_user)])
            self._record_contextualization(trace, queries, original_query=last_user)
            return queries

        # The results of the tools are data the app gave, not turns of the
        # conversation: they do not shape the search.
        chat_history = "".join(f"{m['role']}: {m.get('content') or ''}\n" for m in messages if m.get("role") != "tool")
        if configs is None:
            configs = self._config.partitions
        prompt_name = self._retrieval_prompt_name("query_contextualizer_prompt_name", partition, configs)
        resolve_with_identity = getattr(self._prompt_service, "resolve_prompt_with_identity", None)
        if resolve_with_identity is not None:
            contextualizer = await resolve_with_identity("query_contextualizer", names=[prompt_name])
        else:
            content = await self._prompt_service.resolve_prompt("query_contextualizer", names=[prompt_name])
            contextualizer = ResolvedPrompt.create(
                content, name=prompt_name, source="named" if prompt_name else "default"
            )
        # UTC, not the host clock: the anchors are compared against UTC
        # created_at timestamps, and near midnight the local date is a
        # different day.
        now = datetime.now(UTC)
        prompt = contextualizer.content.format(
            query_language=detect_language(last_user),
            current_date=now.strftime("%A, %B %d, %Y, %H:%M:%S"),
            # Pre-computed week/month/year ranges: the model must not do the
            # calendar arithmetic itself (see core.prompts.calendar_anchors).
            calendar_anchors=calendar_anchors(now),
        )
        llm_messages = [
            {"role": "system", "content": prompt + _QUERY_JSON_HINT},
            {"role": "user", "content": f"Here is the chat history: \n{chat_history}\n"},
        ]
        params = {
            "max_completion_tokens": self._max_contextualized_query_len,
            "response_format": {"type": "json_object"},
            # Structured extraction, not generation: sampling made the same
            # question flip between a date filter and none across requests.
            "temperature": 0,
        }
        started = time.perf_counter()
        last_error: Exception | None = None
        for attempt in (1, 2):
            try:
                resp = await llm.chat(llm_messages, **params)
                content = resp["choices"][0]["message"]["content"]
                queries = SearchQueries.model_validate_json(_json_slice(content))
                self._record_contextualization(
                    trace,
                    queries,
                    original_query=last_user,
                    duration_seconds=time.perf_counter() - started,
                    llm=llm,
                    prompt=contextualizer,
                )
                return queries
            except Exception as exc:
                last_error = exc
                if attempt == 1:
                    logger.warning("Query generation parse error — retrying", error=str(exc))
                else:
                    logger.warning(
                        "Query generation failed twice — falling back to raw user query",
                        error=str(exc),
                    )
        queries = SearchQueries(query_list=[Query(query=last_user)])
        self._record_contextualization(
            trace,
            queries,
            original_query=last_user,
            duration_seconds=time.perf_counter() - started,
            llm=llm,
            prompt=contextualizer,
            fallback_used=True,
            error=last_error,
        )
        return queries

    @staticmethod
    def _record_contextualization(
        trace: RetrievalTraceBuilder | None,
        queries: SearchQueries,
        *,
        original_query: str,
        duration_seconds: float = 0.0,
        llm: LLM | None = None,
        prompt: ResolvedPrompt | None = None,
        fallback_used: bool = False,
        error: Exception | None = None,
    ) -> None:
        if trace is None:
            return
        try:
            trace.contextualization = ContextualizationTrace(
                original_query=original_query,
                subqueries=[
                    ContextualizedSubqueryTrace(
                        query=query.query,
                        temporal_filters=[
                            TemporalFilterTrace(operator=item.operator, value=item.value)
                            for item in (query.temporal_filters or [])
                        ],
                        date_order=query.date_order,
                    )
                    for query in queries.query_list
                ],
                intent=queries.intent,
                requires_retrieval=queries.requires_retrieval,
                fallback_used=fallback_used,
                error=(
                    TraceError(stage="contextualization", message="redacted", kind=type(error).__name__)
                    if error is not None
                    else None
                ),
                duration_seconds=duration_seconds,
                model=getattr(llm, "_model", None),
                prompt=(
                    PromptTrace(content_hash=prompt.content_hash, name=prompt.name, source=prompt.source)
                    if prompt is not None
                    else None
                ),
            )
            trace.timings["contextualization"] = duration_seconds
            trace.record_stage("original_query", status="complete", candidates=[])
            trace.record_stage("contextualized_query", status="complete", candidates=[])
        except Exception as trace_error:
            trace.record_error("contextualization", trace_error)

    @staticmethod
    def _record_contextualization_bypass(
        trace: RetrievalTraceBuilder | None,
        *,
        original_query: str,
    ) -> None:
        if trace is None:
            return
        try:
            trace.contextualization = ContextualizationTrace(
                original_query=original_query,
                bypassed=True,
            )
            trace.record_stage("original_query", status="complete", candidates=[])
            trace.record_stage("contextualized_query", status="not_run", candidates=[])
        except Exception as trace_error:
            trace.record_error("contextualization", trace_error)

    @staticmethod
    def _record_contextualization_not_run(
        trace: RetrievalTraceBuilder | None,
        *,
        original_query: str,
    ) -> None:
        if trace is None:
            return
        try:
            trace.contextualization = ContextualizationTrace(original_query=original_query)
            trace.record_stage("original_query", status="complete", candidates=[])
            trace.record_stage("contextualized_query", status="not_run", candidates=[])
        except Exception as trace_error:
            trace.record_error("contextualization", trace_error)

    # ------------------------------------------------------------------
    # Map-reduce (was map_reduce.RAGMapReduce — no LangChain)
    # ------------------------------------------------------------------

    async def _infer_relevancy(self, query: str, doc) -> tuple[bool, str]:
        # Deliberately pinned to the static ``self._llm`` (the settings.llm env
        # client) — NOT the resolved catalog default the answer uses, so a
        # map-reduce request's sub-calls may run on a different model than its
        # answer. Map-reduce is slated for a full post-release refactor; routing
        # it through the resolved chat_llm is part of that work.
        async with get_llm_semaphore():
            try:
                resp = await self._llm.chat(
                    [
                        {"role": "system", "content": _MAP_SYSTEM_PROMPT},
                        {"role": "user", "content": _MAP_USER_PROMPT.format(query=query, content=doc.page_content)},
                    ],
                    max_tokens=512,
                    temperature=0.3,
                    response_format={"type": "json_object"},
                )
                data = json.loads(_json_slice(resp["choices"][0]["message"]["content"]))
                return bool(data.get("relevancy", False)), str(data.get("summary", "") or "")
            except Exception as e:
                logger.error("Error during chunk relevancy inference", error=str(e))
                return False, ""

    async def _map_reduce(self, query: str, docs: list) -> list:
        """LLM relevancy filter + summarisation, batched with early stop."""

        async def _batch(chunks: list, summaries: list) -> bool:
            outputs = await asyncio.gather(*[self._infer_relevancy(query, c) for c in chunks])
            terminate = all(not rel for rel, _ in outputs[-self._mr_expansion :])
            for (rel, summary), chunk in zip(outputs, chunks, strict=True):
                if rel:
                    summaries.append(_summary_doc(chunk, summary))
            return terminate

        summaries: list = []
        initial, remaining = docs[: self._mr_initial], docs[self._mr_initial :]
        terminate = await _batch(initial, summaries)
        if terminate or not remaining or len(summaries) >= self._mr_max:
            return summaries

        for i in range(0, len(remaining), self._mr_expansion):
            n = min(self._mr_expansion, self._mr_max - len(summaries))
            if n <= 0:
                break
            terminate = await _batch(remaining[i : i + n], summaries)
            if terminate or len(summaries) >= self._mr_max:
                break
        logger.debug("Map reduce completed", relevant_chunks_count=len(summaries))
        return summaries

    # ------------------------------------------------------------------
    # Preparation (was RagPipeline._prepare_for_chat_completion)
    # ------------------------------------------------------------------

    async def _prepare_chat(
        self,
        partition: list[str] | None,
        payload: dict,
        llm: LLM | None = None,
        trace: RetrievalTraceBuilder | None = None,
        max_prompt_tokens: int | None = None,
        *,
        configs: dict[str, PartitionConfig] | None = None,
    ):
        if configs is None:
            configs = self._partition_configs_for_request(partition)
        messages = _history_window(payload["messages"], self._resolve_chat_history_depth(partition, configs))
        custom_prompt, messages = _split_leading_system_prompt(payload["messages"], messages)
        if not messages:
            raise ValidationError("Request must contain at least one non-system message")

        metadata = payload.get("metadata") or {}
        use_map_reduce = metadata.get("use_map_reduce", False)
        spoken_style = metadata.get("spoken_style_answer", False)
        use_websearch = metadata.get("websearch", False)
        workspace = metadata.get("workspace")
        attachment_ids = _extract_attachment_ids(metadata)

        effective_retrieval_options = self._effective_retrieval_options(metadata)
        retrieval_top_k = effective_retrieval_options.get("top_k")
        top_k = self._mr_max if use_map_reduce else None
        retrieval_overrides = {key: value for key, value in effective_retrieval_options.items() if key != "top_k"}

        filter_params = None
        indexed_attachment_ids: list[str] = []
        if workspace and partition:
            scope = await self._workspace.resolve_scope(workspace, partition)
            if scope is None:
                raise WorkspaceNotFoundError(f"Workspace '{workspace}' not found.")
            # A workspace belongs to exactly one partition — narrow retrieval to
            # it even for an "openrag-all" / multi-partition request, otherwise
            # file_id-only filtering could match a same-named file in another
            # partition the caller also has access to (#706).
            partition = [scope.partition]
            if attachment_ids:
                # Attachments narrow the workspace, never widen it: only the
                # attached files that belong to it are searched.
                indexed_attachment_ids = _within_workspace(attachment_ids, scope.file_ids)
                filter_params = {"file_id": indexed_attachment_ids}
                scope_kind = "attachment"
            else:
                filter_params = {"file_id": scope.file_ids}
                scope_kind = "workspace"
            if trace is not None:
                filter_params[TRACE_FILE_SCOPE_KIND_KEY] = scope_kind
        elif attachment_ids and partition:
            # No ownership check needed: file_id is ANDed with the server-fixed
            # partition (or, for the "all" wildcard, SUPER_ADMIN_MODE-only).
            indexed_attachment_ids = await self._existing_file_ids(attachment_ids, partition)
            filter_params = {"file_id": indexed_attachment_ids}
            if trace is not None:
                filter_params[TRACE_FILE_SCOPE_KIND_KEY] = "attachment"

        last_user_message = _latest_user_query(messages)
        casual_policy = casual_message_policy(last_user_message)
        normalized_last_user = normalize_casual_message(last_user_message)
        acknowledgement_reaction = _is_thumbs_up_reaction(last_user_message)
        acknowledgement_candidate = normalized_last_user in CASUAL_ACKNOWLEDGEMENTS or acknowledgement_reaction
        contextual_acknowledgement = normalized_last_user in CASUAL_ACKNOWLEDGEMENTS or (
            acknowledgement_reaction and RAGMODE(self._rag_mode) is RAGMODE.CHATBOTRAG
        )
        if contextual_acknowledgement:
            # Short acknowledgements need the full history: they can be thanks
            # after a social question or acceptance of a factual offer.
            casual_policy = None
        if messages[-1].get("role") == "tool":
            # The LLM goes on with the result of its tool call: the request of
            # the user it serves is answered in full, however short it is.
            casual_policy = None
            acknowledgement_candidate = False
        explicitly_required = metadata.get("require_retrieval") is True
        existing_force_retrieval = use_websearch or use_map_reduce or bool(indexed_attachment_ids)

        retrieval_forced = explicitly_required or existing_force_retrieval
        queries: SearchQueries | None = None
        bypass_contextualization = metadata.get("bypass_query_contextualization") is True
        configuration_fingerprint = "unavailable"
        resolved_retrieval_plan = None

        if bypass_contextualization:
            queries = SearchQueries(query_list=[Query(query=last_user_message)])
            self._record_contextualization_bypass(trace, original_query=last_user_message)
        elif casual_policy is None or retrieval_forced:
            queries = await self.generate_query(messages, llm=llm, partition=partition, trace=trace, configs=configs)
            usable_queries = [query for query in queries.query_list if query.query.strip()]
            if (
                acknowledgement_candidate
                and not retrieval_forced
                and queries.intent == "gratitude"
                and not queries.requires_retrieval
                and not usable_queries
            ):
                casual_policy = CasualMessagePolicy(
                    "acknowledgement", _acknowledgement_language(messages, last_user_message)
                )
            elif not usable_queries:
                queries = SearchQueries(query_list=[Query(query=last_user_message)])
                self._mark_contextualization_fallback(trace, queries)
            elif len(usable_queries) != len(queries.query_list):
                queries = queries.model_copy(update={"query_list": usable_queries})

        if trace is not None:
            contextualizer_prompt = trace.contextualization.prompt if trace.contextualization is not None else None
            resolve_plan = getattr(self._retrieval, "resolve_retrieval_plan", None)
            if partition is not None and resolve_plan is not None:
                try:
                    resolved_retrieval_plan = await resolve_plan(
                        partition,
                        top_k=retrieval_top_k,
                        contextualizer_prompt=contextualizer_prompt,
                        partition_configs=configs,
                        **retrieval_overrides,
                    )
                except Exception as error:  # noqa: BLE001 - legacy resolution below keeps telemetry optional
                    trace.record_error("configuration_resolution", error)
            configuration_fingerprint = await self._configuration_fingerprint(
                partition,
                effective_options=effective_retrieval_options,
                contextualizer_prompt=contextualizer_prompt,
                resolved_plan=resolved_retrieval_plan,
            )

        # The history as the model gets it, so the window is checked against what is sent.
        messages = self._sanitize_messages(messages)

        if casual_policy is not None and not retrieval_forced:
            if trace is not None and trace.contextualization is None:
                trace.contextualization = ContextualizationTrace(
                    original_query=last_user_message,
                    subqueries=[],
                    intent=casual_policy.intent,
                    requires_retrieval=False,
                )
                trace.record_stage("original_query", status="complete", candidates=[])
                trace.record_stage("contextualized_query", status="not_run", candidates=[])
            casual_prompt = build_casual_response_prompt(
                casual_policy.intent, casual_policy.language, assistant_name=self._config.server.assistant_name
            )
            payload["messages"] = prepend_system_prompt(
                messages,
                casual_prompt,
                context="",
                current_date=datetime.now().strftime("%A, %B %d, %Y, %H:%M:%S"),
                custom_prompt=custom_prompt,
            )
            if max_prompt_tokens is not None:
                sent = _messages_tokens(payload["messages"]) + tool_definition_tokens(payload, get_num_tokens())
                if sent > max_prompt_tokens:
                    raise ContextWindowExceededError(sent, max_prompt_tokens)
            return _PrepareChatResult(
                payload,
                [],
                [],
                [],
                [],
                True,
                indexed_attachment_ids,
                configuration_fingerprint,
                True,
            )

        if queries is None:  # pragma: no cover - guarded by the casual return above
            queries = SearchQueries(query_list=[Query(query=last_user_message)])

        web_results: list = []
        if partition is not None and use_websearch:
            chunks, web_lists = await self._gather_rag_and_web(
                queries,
                partition,
                top_k,
                filter_params,
                retrieval_top_k=retrieval_top_k,
                trace=trace,
                resolved_plan=resolved_retrieval_plan,
                partition_configs=configs,
                **retrieval_overrides,
            )
            web_results = _dedupe_web(web_lists)
        elif partition is not None:
            trace_kwargs = {"trace": trace} if trace is not None else {}
            chunks = await self._retrieval.retrieve_multi(
                partitions=partition,
                search_queries=queries,
                top_k=top_k,
                retrieval_top_k=retrieval_top_k,
                filter_params=filter_params,
                **retrieval_overrides,
                **trace_kwargs,
                partition_configs=configs,
                **({"resolved_plan": resolved_retrieval_plan} if resolved_retrieval_plan is not None else {}),
            )
        else:
            web_results = _dedupe_web(await asyncio.gather(*[self._web.search(q.query) for q in queries.query_list]))
            chunks = []

        if trace is not None and partition is not None and metadata.get("compare_original_query") is True:
            await self._compare_original_query(
                trace,
                original_query=last_user_message,
                partition=partition,
                top_k=top_k,
                retrieval_top_k=retrieval_top_k,
                filter_params=filter_params,
                configuration_fingerprint=configuration_fingerprint,
                resolved_plan=resolved_retrieval_plan,
                partition_configs=configs,
                **retrieval_overrides,
            )

        if not chunks and not web_results and partition is None:
            return _PrepareChatResult(
                payload,
                [],
                [],
                [],
                [],
                False,
                indexed_attachment_ids,
                configuration_fingerprint,
            )

        docs = [c.to_langchain() for c in chunks]

        # Full retrieval set, captured right after retrieval — before map-reduce
        # replaces `docs` with LLM-generated summaries, and before the
        # token-budget selection below drops anything that didn't fit in the
        # prompt. Kept separately for `all_retrieved_sources` (debugging/eval),
        # while `docs`/`web_results` stay map-reduced and budget-truncated to
        # match what the LLM actually saw and the citation indices it cites
        # (#847 review — the map-reduce gap was called out in a follow-up pass).
        retrieved_docs = docs
        retrieved_web_results = web_results

        prompt_type = "spoken_style_answer" if spoken_style else "sys_prompt"
        tmpl = await self._prompt_service.resolve_prompt(
            prompt_type, names=[self._generation_prompt_name(prompt_type, partition, configs)]
        )
        current_date = datetime.now().strftime("%A, %B %d, %Y, %H:%M:%S")
        # What the window leaves for sources once the instructions, the
        # conversation and the client's tool definitions are in. A conversation
        # it can't hold fails here, before map-reduce, rather than at the provider.
        room = None
        tools_tokens = tool_definition_tokens(payload, get_num_tokens())
        if max_prompt_tokens is not None:
            without_sources = prepend_system_prompt(
                messages, tmpl, context="", current_date=current_date, custom_prompt=custom_prompt
            )
            room = max_prompt_tokens - _messages_tokens(without_sources) - tools_tokens
            if room < 0:
                raise ContextWindowExceededError(max_prompt_tokens - room, max_prompt_tokens)

        if use_map_reduce and docs:
            docs = await self._map_reduce(" ".join(q.query for q in queries.query_list), docs)

        # Web results come out of the same room, so they can't take more than it either.
        web_max_tokens = self._web.max_tokens if room is None else min(self._web.max_tokens, room)
        web_formatted, web_source_numbers, web_tokens = "", [], 0
        web_start_index = 1
        if web_results:
            web_formatted, web_source_numbers, web_tokens = format_web_context(
                web_results,
                length_function=get_num_tokens(),
                start_index=web_start_index,
                max_tokens=web_max_tokens,
            )
        headroom = None if room is None else room - web_tokens
        candidates = docs
        docs = [docs[i] for i in self._fit_sources(docs, partition, headroom, configs)]

        def assemble(docs: list, web_candidates: list) -> tuple[list[dict], list]:
            """The answer messages with *docs*, then the *web_candidates* that fit after them."""
            context = _documents_context(order_chunks_by_date(docs, queries.date_order), any_retrieved=bool(candidates))
            web_shown: list = []
            if web_candidates:
                start = len(docs) + 1
                web_formatted, numbers, _ = format_web_context(
                    web_candidates, length_function=get_num_tokens(), start_index=start, max_tokens=web_max_tokens
                )
                web_shown = [web_candidates[n - start] for n in numbers]
                context = f"{context}{SOURCE_SEPARATOR}{web_formatted}" if docs else web_formatted
            answer_messages = prepend_system_prompt(
                messages, tmpl, context=context, current_date=current_date, custom_prompt=custom_prompt
            )
            return answer_messages, web_shown

        web_candidates = web_results
        new_messages, web_results = assemble(docs, web_candidates)
        # The sources were sized part by part, without the separators between
        # documents and web results or the web results' final numbering: measure
        # what is sent, and drop sources (documents first) until it fits. With
        # none left, the prompt can still carry what the room above didn't
        # measure: the no-document message when retrieval found nothing.
        while max_prompt_tokens is not None:
            sent = _messages_tokens(new_messages) + tools_tokens
            if sent <= max_prompt_tokens:
                break
            if not (docs or web_results):
                raise ContextWindowExceededError(sent, max_prompt_tokens)
            if docs:
                docs = docs[:-1]
            else:
                web_candidates = web_results[:-1]
            new_messages, web_results = assemble(docs, web_candidates)
        payload["messages"] = new_messages
        return _PrepareChatResult(
            payload,
            # The order they were rendered in: citation numbers index into it.
            order_chunks_by_date(docs, queries.date_order),
            web_results,
            retrieved_docs,
            retrieved_web_results,
            True,
            indexed_attachment_ids,
            configuration_fingerprint,
        )

    async def _existing_file_ids(self, file_ids: list[str], partitions: list[str]) -> list[str]:
        """Order-preserving, deduplicated subset of ``file_ids`` indexed in ``partitions``.

        ``"all"`` (``SUPER_ADMIN_MODE`` wildcard) takes an unscoped lookup instead
        of a per-partition one.
        """
        if "all" in partitions:
            if len(partitions) > 1:
                raise ValueError("`partitions` cannot mix the wildcard with explicit values.")
            found = set(await self._workspace.get_existing_file_ids_any_partition(file_ids))
        else:
            results = await asyncio.gather(*(self._workspace.get_existing_file_ids(p, file_ids) for p in partitions))
            found = {fid for r in results for fid in r}
        return [fid for fid in dict.fromkeys(file_ids) if fid in found]

    async def _gather_rag_and_web(
        self,
        queries,
        partition,
        top_k,
        filter_params,
        retrieval_top_k=None,
        trace=None,
        resolved_plan=None,
        **retrieval_overrides,
    ):
        # Fuse the doc branch through retrieve_multi so a partition's rrf_k drives
        # its sub-query fusion here too (#707). Previously this used
        # retrieve_per_query + fuse() at the hardcoded 60, so enabling websearch
        # silently ignored rrf_k and the same preset fused differently depending
        # on the websearch toggle.
        trace_kwargs = {"trace": trace} if trace is not None else {}
        rag = self._retrieval.retrieve_multi(
            partitions=partition,
            search_queries=queries,
            top_k=top_k,
            retrieval_top_k=retrieval_top_k,
            filter_params=filter_params,
            **retrieval_overrides,
            **trace_kwargs,
            **({"resolved_plan": resolved_plan} if resolved_plan is not None else {}),
        )
        web = asyncio.gather(*[self._web.search(q.query) for q in queries.query_list])
        chunks, web_lists = await asyncio.gather(rag, web)
        return chunks, web_lists

    @staticmethod
    def _mark_contextualization_fallback(
        trace: RetrievalTraceBuilder | None,
        queries: SearchQueries,
    ) -> None:
        if trace is None or trace.contextualization is None:
            return
        trace.contextualization = trace.contextualization.model_copy(
            update={
                "fallback_used": True,
                "subqueries": [
                    ContextualizedSubqueryTrace(query=query.query, temporal_filters=[]) for query in queries.query_list
                ],
            }
        )

    async def _compare_original_query(
        self,
        trace: RetrievalTraceBuilder,
        *,
        original_query: str,
        partition: list[str],
        top_k: int | None,
        retrieval_top_k: int | None,
        filter_params: dict | None,
        configuration_fingerprint: str,
        resolved_plan=None,
        **retrieval_overrides,
    ) -> None:
        """Run an isolated diagnostic retrieval that cannot alter the answer."""
        diagnostics = trace.diagnostics
        shadow = RetrievalTraceBuilder(
            request_id=f"{trace.request_id}:original",
            original_query=original_query,
            diagnostics=RetrievalDiagnosticsContext(
                candidate_limit=diagnostics.candidate_limit,
                query_mode=diagnostics.query_mode,
                compare_original_query=diagnostics.compare_original_query,
                effective_options=diagnostics.effective_options,
            ),
        )
        started = time.perf_counter()
        status = "complete"
        try:
            await self._retrieval.retrieve_multi(
                partitions=partition,
                search_queries=SearchQueries(query_list=[Query(query=original_query)]),
                top_k=top_k,
                retrieval_top_k=retrieval_top_k,
                filter_params=filter_params,
                trace=shadow,
                **retrieval_overrides,
                **({"resolved_plan": resolved_plan} if resolved_plan is not None else {}),
            )
        except Exception as error:  # noqa: BLE001 - comparison is optional telemetry
            status = "error"
            shadow.record_error("original_query", error)
        shadow.timings["total"] = time.perf_counter() - started
        finished = shadow.finish(configuration_fingerprint=configuration_fingerprint)
        trace.comparisons["original_query"] = {
            "status": status,
            "stages": finished["stages"],
            "timings": finished["timings"],
            "errors": finished["errors"],
            "query_traces": finished.get("query_traces", []),
            "configuration_fingerprint": finished["configuration_fingerprint"],
            **{
                key: finished[key]
                for key in (
                    "candidate_limit",
                    "candidates_truncated",
                    "query_trace_limit",
                    "query_traces_truncated",
                    "trace_truncated",
                    "serialized_size_limit",
                )
                if key in finished
            },
        }

    def _effective_retrieval_options(self, metadata: dict) -> dict[str, object]:
        options: dict[str, object] = {}
        top_k = metadata.get("retrieval_top_k")
        if top_k is not None:
            options["top_k"] = top_k
        threshold = metadata.get("retrieval_similarity_threshold")
        if threshold is not None:
            options["similarity_threshold"] = float(threshold)
        if metadata.get("retrieval_disable_reranker") is True:
            options["disable_reranker"] = True
        if metadata.get("retrieval_disable_expansion") is True:
            options["disable_expansion"] = True
        return options

    def _retrieval_diagnostics_context(self, metadata: dict) -> RetrievalDiagnosticsContext:
        if metadata.get("compare_original_query") is True:
            query_mode = "compare"
        elif metadata.get("bypass_query_contextualization") is True:
            query_mode = "original"
        else:
            query_mode = "contextualized"
        return RetrievalDiagnosticsContext(
            query_mode=query_mode,
            compare_original_query=metadata.get("compare_original_query") is True,
            effective_options=self._effective_retrieval_options(metadata),
        )

    async def _configuration_fingerprint(
        self,
        partitions: list[str] | None,
        *,
        effective_options: dict[str, object] | None = None,
        contextualizer_prompt: PromptTrace | None = None,
        resolved_plan=None,
    ) -> str:
        if not partitions:
            return "unavailable"
        if resolved_plan is not None:
            return str(resolved_plan.configuration_fingerprint)
        resolved_fingerprint = getattr(self._retrieval, "resolved_configuration_fingerprint", None)
        fingerprint = getattr(self._retrieval, "configuration_fingerprint", None)
        if resolved_fingerprint is None and fingerprint is None:
            return "unavailable"
        try:
            if resolved_fingerprint is not None:
                stored_fingerprint = str(
                    await resolved_fingerprint(
                        partitions,
                        contextualizer_prompt=contextualizer_prompt,
                    )
                )
            else:
                stored_fingerprint = str(fingerprint(partitions))
            if not effective_options:
                return stored_fingerprint
            return canonical_fingerprint(
                {
                    "stored_configuration_fingerprint": stored_fingerprint,
                    "effective_request_overrides": effective_options,
                }
            )
        except Exception:  # noqa: BLE001 - telemetry must never fail a request
            return "unavailable"

    async def _prepare_completions(
        self,
        partition: list[str],
        payload: dict,
        llm: LLM | None = None,
        max_prompt_tokens: int | None = None,
        *,
        configs: dict[str, PartitionConfig] | None = None,
    ):
        if configs is None:
            configs = self._partition_configs_for_request(partition)
        prompt = payload["prompt"]
        metadata = payload.get("metadata") or {}
        # partition= is ours: the retrieval preset's query_contextualizer is
        # resolved per partition. The skip below is from #807.
        queries = await self.generate_query(
            [{"role": "user", "content": prompt}], llm=llm, partition=partition, configs=configs
        )
        prompt_type = "spoken_style_answer" if metadata.get("spoken_style_answer", False) else "sys_prompt"
        tmpl = await self._prompt_service.resolve_prompt(
            prompt_type, names=[self._generation_prompt_name(prompt_type, partition, configs)]
        )
        current_date = datetime.now().strftime("%A, %B %d, %Y, %H:%M:%S")

        def render(context: str) -> str:
            instructions = tmpl.format(context=context, current_date=current_date, custom_prompt="")
            return f"{instructions}\n\n# User request\n{prompt}"

        # What the window leaves for sources once the instructions and the
        # prompt are in. A prompt it can't hold fails here rather than at the
        # provider.
        room = None
        if max_prompt_tokens is not None:
            room = max_prompt_tokens - get_num_tokens()(render(""))
            if room < 0:
                raise ContextWindowExceededError(max_prompt_tokens - room, max_prompt_tokens)

        retrieved_docs: list = []
        if not queries.query_list:
            if not queries.requires_retrieval and metadata.get("require_retrieval") is not True:
                docs, context = [], ""
            else:
                queries = SearchQueries(query_list=[Query(query=prompt)])
        if queries.query_list:
            chunks = await self._retrieval.retrieve_multi(
                partitions=partition, search_queries=queries, partition_configs=configs
            )
            docs = [c.to_langchain() for c in chunks]
            # Full retrieval set before the token-budget selection below, kept
            # separately for `all_retrieved_sources` (#847).
            retrieved_docs = docs
            docs = [docs[i] for i in self._fit_sources(docs, partition, room, configs)]
            context = _documents_context(
                order_chunks_by_date(docs, queries.date_order), any_retrieved=bool(retrieved_docs)
            )
            # Sized part by part: measure what is sent and drop documents until
            # it fits. With none left, the no-document message can still overflow.
            while max_prompt_tokens is not None:
                sent = get_num_tokens()(render(context))
                if sent <= max_prompt_tokens:
                    break
                if not docs:
                    raise ContextWindowExceededError(sent, max_prompt_tokens)
                docs = docs[:-1]
                context = _documents_context(
                    order_chunks_by_date(docs, queries.date_order), any_retrieved=bool(retrieved_docs)
                )
            docs = order_chunks_by_date(docs, queries.date_order)

        payload["prompt"] = render(context)
        return payload, docs, retrieved_docs

    # ------------------------------------------------------------------
    # Message sanitization
    # ------------------------------------------------------------------

    @staticmethod
    def _sanitize_messages(messages: list[dict]) -> list[dict]:
        """Replace empty-content ``role="assistant"`` messages with a placeholder.

        Some LLMs reject an assistant turn with no content. Substituting a
        placeholder preserves role alternation (no consecutive same-role
        messages are created). This should normally never happen, but we do it
        as a safeguard against a client sending a malformed history.

        An assistant message carrying ``tool_calls`` / ``function_call`` is
        legitimately content-free and is left untouched.
        """

        def _is_empty_content(content: object) -> bool:
            if content is None:
                return True
            if isinstance(content, str):
                return not content.strip()
            if isinstance(content, list):
                return not content
            return False

        result = []
        replaced_count = 0
        for msg in messages:
            should_replace_msg = (
                msg.get("role") == "assistant"
                and not msg.get("tool_calls")
                and not msg.get("function_call")
                and _is_empty_content(msg.get("content"))
            )
            if should_replace_msg:
                result.append({**msg, "content": "NO_CONTENT"})
                replaced_count += 1
            else:
                result.append(msg)
        if replaced_count:
            logger.warning(
                "Replaced empty assistant message(s) with NO_CONTENT placeholder before LLM call — "
                "this should normally never happen; likely a client-side history persistence "
                "or streaming response issue",
                replaced_count=replaced_count,
            )
        return result

    # ------------------------------------------------------------------
    # Public API (router = transport)
    # ------------------------------------------------------------------

    async def diagnose_retrieval(
        self,
        *,
        partitions: list[str],
        messages: list[dict],
        query_mode: str = "contextualized",
        top_k: int | None = None,
        similarity_threshold: float | None = None,
        disable_reranker: bool = False,
        disable_expansion: bool = False,
        request_id: str | None = None,
        resolved_request: ResolvedChatRequest | None = None,
    ) -> dict[str, object]:
        """Run contextualization and retrieval diagnostics without answer generation."""
        if query_mode not in {"contextualized", "original", "compare"}:
            raise ValueError(f"Unsupported diagnostic query mode: {query_mode}")
        metadata: dict[str, object] = {
            "include_retrieval_trace": True,
            "require_retrieval": True,
            "bypass_query_contextualization": query_mode == "original",
            "compare_original_query": query_mode == "compare",
        }
        if top_k is not None:
            metadata["retrieval_top_k"] = top_k
        if similarity_threshold is not None:
            metadata["retrieval_similarity_threshold"] = similarity_threshold
        if disable_reranker:
            metadata["retrieval_disable_reranker"] = True
        if disable_expansion:
            metadata["retrieval_disable_expansion"] = True

        original_query = _latest_user_query(messages)
        trace = RetrievalTraceBuilder(
            request_id=request_id or str(uuid.uuid4()),
            original_query=original_query,
            diagnostics=self._retrieval_diagnostics_context(metadata),
        )
        started = time.perf_counter()
        resolved = resolved_request if resolved_request is not None else self.resolve_chat_request(partitions)
        result = await self._prepare_chat(
            partitions,
            {"messages": messages, "metadata": metadata},
            resolved.llm,
            trace=trace,
            configs=resolved.configs,
        )
        trace.timings["total"] = time.perf_counter() - started
        return trace.finish(configuration_fingerprint=result.configuration_fingerprint)

    async def chat(
        self,
        *,
        partitions: list[str] | None,
        payload: dict,
        prepare_sources: PrepareSources,
        model_name: str,
        request_id: str | None = None,
        max_prompt_tokens: int | None = None,
        resolved_request: ResolvedChatRequest | None = None,
    ) -> dict:
        """Non-streaming chat completion → finalized OpenAI dict.

        *max_prompt_tokens* is what the answering model's window leaves for the
        prompt (window minus output); the retrieved sources are capped to fit
        it. ``None`` means the window is unknown: only ``top_n`` caps them.
        Raises ``ContextWindowExceededError`` (413) when the instructions and
        the conversation alone don't fit in it.
        """
        request_started = time.perf_counter()
        metadata = payload.get("metadata") or {}
        include_all_retrieved = metadata.get("include_all_retrieved_sources") is True
        include_trace = metadata.get("include_retrieval_trace") is True
        original_query = _latest_user_query(payload.get("messages", []))
        trace = (
            RetrievalTraceBuilder(
                request_id=request_id or str(uuid.uuid4()),
                original_query=original_query,
                diagnostics=self._retrieval_diagnostics_context(metadata),
            )
            if include_trace
            else None
        )
        configuration_fingerprint = "unavailable"
        resolved = resolved_request if resolved_request is not None else self.resolve_chat_request(partitions)
        llm = resolved.llm
        citation_protocol_active = False
        retry_empty_response = True
        if partitions is None and not metadata.get("websearch", False):
            docs, web_results, retrieved_docs, retrieved_web_results = [], [], [], []
            attachments: list[str] = []
            self._record_contextualization_not_run(trace, original_query=original_query)
        else:
            result = await self._prepare_chat(
                partitions, payload, llm, trace=trace, max_prompt_tokens=max_prompt_tokens, configs=resolved.configs
            )
            payload = result.payload
            docs = result.docs
            web_results = result.web_results
            retrieved_docs = result.retrieved_docs
            retrieved_web_results = result.retrieved_web_results
            citation_protocol_active = result.citation_protocol_active
            attachments = result.indexed_attachment_ids
            configuration_fingerprint = result.configuration_fingerprint
            retry_empty_response = result.retry_empty_response
        sources = prepare_sources(docs, web_results)
        # `all_retrieved_sources` is debug/eval telemetry, not needed by most
        # callers — skip building it (and calling prepare_sources on the full,
        # uncapped retrieval set) unless the caller opted in (#847 review).
        all_sources = prepare_sources(retrieved_docs, retrieved_web_results) if include_all_retrieved else None
        structured_output = _is_structured_output(payload)

        payload["messages"] = self._sanitize_messages(payload["messages"])
        chunk = await llm.chat(payload["messages"], **_sampling(payload))
        chunk["model"] = model_name
        content = chunk.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
        if citation_protocol_active and not structured_output:
            clean, citations = extract_and_strip_sources_block(
                content,
                include_inline_markers=bool(sources),
            )
        else:
            clean, citations = content, None
        response_message = chunk["choices"][0]["message"]
        retry_failed = False
        can_retry = (
            retry_empty_response
            and not structured_output
            and chunk["choices"][0].get("finish_reason") in (None, "stop")
            and not clean.strip()
            and not response_message.get("tool_calls")
            and not response_message.get("refusal")
        )
        if can_retry:
            try:
                retry_chunk = await llm.chat(_empty_response_retry_messages(payload["messages"]), **_sampling(payload))
            except Exception as exc:
                retry_failed = True
                logger.opt(exception=exc).log(
                    _retry_failure_level(exc, caller_endpoint=_targets_caller_endpoint(llm, payload)),
                    "Empty-response retry failed; returning a short fallback",
                    error=str(exc),
                )
            else:
                retry_chunk["model"] = model_name
                retry_content = retry_chunk.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
                if citation_protocol_active:
                    clean, citations = extract_and_strip_sources_block(
                        retry_content,
                        include_inline_markers=bool(sources),
                    )
                else:
                    clean, citations = retry_content, None
                chunk = retry_chunk
                response_message = chunk["choices"][0]["message"]

        response_truncated = chunk["choices"][0].get("finish_reason") == "length"
        if (
            retry_empty_response
            and not structured_output
            and not clean.strip()
            and not response_message.get("tool_calls")
            and not response_message.get("function_call")
            and not response_message.get("refusal")
            and chunk["choices"][0].get("finish_reason") in (None, "stop", "length")
        ):
            clean = _empty_response_fallback(payload["messages"])
            chunk["choices"][0]["finish_reason"] = "stop"
        response_message["content"] = clean
        extra = _build_extra_payload(sources, citations, all_sources, include_all_retrieved=include_all_retrieved)
        if retry_failed or response_truncated:
            extra["truncated"] = True
        if metadata.get("attachments"):
            # Indicate which attachments were actually searched to generate the answer.
            extra["attachments"] = attachments
        if trace is not None:
            if trace.contextualization is None:
                self._record_contextualization(
                    trace,
                    SearchQueries(query_list=[Query(query=original_query)]),
                    original_query=original_query,
                )
            trace.timings["total"] = time.perf_counter() - request_started
            extra["retrieval_trace"] = trace.finish(configuration_fingerprint=configuration_fingerprint)
        chunk["extra"] = extra
        return chunk

    async def chat_stream(
        self,
        *,
        partitions: list[str] | None,
        payload: dict,
        prepare_sources: PrepareSources,
        model_name: str,
        request_id: str | None = None,
        max_prompt_tokens: int | None = None,
        resolved_request: ResolvedChatRequest | None = None,
    ) -> AsyncIterator[str]:
        """Streaming chat completion → SSE strings with filtered sources (*max_prompt_tokens*: see ``chat``)."""
        request_started = time.perf_counter()
        metadata = payload.get("metadata") or {}
        include_all_retrieved = metadata.get("include_all_retrieved_sources") is True
        include_trace = metadata.get("include_retrieval_trace") is True
        original_query = _latest_user_query(payload.get("messages", []))
        trace = (
            RetrievalTraceBuilder(
                request_id=request_id or str(uuid.uuid4()),
                original_query=original_query,
                diagnostics=self._retrieval_diagnostics_context(metadata),
            )
            if include_trace
            else None
        )
        configuration_fingerprint = "unavailable"
        resolved = resolved_request if resolved_request is not None else self.resolve_chat_request(partitions)
        llm = resolved.llm
        citation_protocol_active = False
        retry_empty_response = True
        if partitions is None and not metadata.get("websearch", False):
            docs, web_results, retrieved_docs, retrieved_web_results = [], [], [], []
            attachments: list[str] = []
            self._record_contextualization_not_run(trace, original_query=original_query)
        else:
            result = await self._prepare_chat(
                partitions, payload, llm, trace=trace, max_prompt_tokens=max_prompt_tokens, configs=resolved.configs
            )
            payload = result.payload
            docs = result.docs
            web_results = result.web_results
            retrieved_docs = result.retrieved_docs
            retrieved_web_results = result.retrieved_web_results
            citation_protocol_active = result.citation_protocol_active
            attachments = result.indexed_attachment_ids
            configuration_fingerprint = result.configuration_fingerprint
            retry_empty_response = result.retry_empty_response
        sources = prepare_sources(docs, web_results)
        all_sources = prepare_sources(retrieved_docs, retrieved_web_results) if include_all_retrieved else None
        structured_output = _is_structured_output(payload)

        extra_fields = {"attachments": attachments} if metadata.get("attachments") else {}
        terminal_extra_fields = None
        if trace is not None:
            if trace.contextualization is None:
                self._record_contextualization(
                    trace,
                    SearchQueries(query_list=[Query(query=original_query)]),
                    original_query=original_query,
                )

            def finish_trace() -> dict:
                trace.timings["total"] = time.perf_counter() - request_started
                return {"retrieval_trace": trace.finish(configuration_fingerprint=configuration_fingerprint)}

            terminal_extra_fields = finish_trace

        payload["messages"] = self._sanitize_messages(payload["messages"])

        caller_endpoint = _targets_caller_endpoint(llm, payload)

        def filtered_stream(messages):
            return stream_with_source_filtering(
                llm.stream_chat(messages, **_sampling(payload)),
                sources,
                model_name,
                all_sources=all_sources,
                include_all_retrieved=include_all_retrieved,
                citation_protocol_active=citation_protocol_active and not structured_output,
                extra_fields=extra_fields or None,
                terminal_extra_fields=terminal_extra_fields,
                caller_endpoint=caller_endpoint,
            )

        response_stream = filtered_stream(payload["messages"])
        if retry_empty_response and not structured_output:
            fallback_extra = _build_extra_payload(
                sources, None, all_sources, include_all_retrieved=include_all_retrieved
            )
            if extra_fields:
                fallback_extra.update(extra_fields)
            response_stream = _retry_empty_response_stream(
                response_stream,
                lambda: filtered_stream(_empty_response_retry_messages(payload["messages"])),
                fallback_text=_empty_response_fallback(payload["messages"]),
                fallback_extra=fallback_extra,
                model_name=model_name,
                caller_endpoint=caller_endpoint,
            )
        async for sse_line in response_stream:
            yield sse_line

    async def complete(
        self,
        *,
        partitions: list[str] | None,
        payload: dict,
        prepare_sources: PrepareSources,
        max_prompt_tokens: int | None = None,
        resolved_request: ResolvedChatRequest | None = None,
    ) -> dict:
        """Non-streaming text completion → finalized OpenAI dict (*max_prompt_tokens*: see ``chat``)."""
        metadata = payload.get("metadata") or {}
        include_all_retrieved = metadata.get("include_all_retrieved_sources") is True
        resolved = resolved_request if resolved_request is not None else self.resolve_chat_request(partitions)
        llm = resolved.llm
        citation_protocol_active = partitions is not None
        if partitions is None:
            docs, retrieved_docs = [], []
        else:
            payload, docs, retrieved_docs = await self._prepare_completions(
                partitions, payload, llm, max_prompt_tokens=max_prompt_tokens, configs=resolved.configs
            )
        sources = prepare_sources(docs, [])
        all_sources = prepare_sources(retrieved_docs, []) if include_all_retrieved else None
        structured_output = _is_structured_output(payload)

        resp = await llm.generate(payload["prompt"], **_sampling(payload, key="prompt"))
        text = resp.get("choices", [{}])[0].get("text", "") or ""
        if citation_protocol_active and not structured_output:
            clean, citations = extract_and_strip_sources_block(
                text,
                include_inline_markers=bool(sources),
            )
        else:
            clean, citations = text, None
        resp["choices"][0]["text"] = clean
        resp["extra"] = _build_extra_payload(
            sources, citations, all_sources, include_all_retrieved=include_all_retrieved
        )
        return resp


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


_EMPTY_RESPONSE_RETRY_INSTRUCTION = (
    "Your previous response was empty after response filtering. Try once more using the conversation, "
    "the supplied context, and the response language already specified above. If the context does not support a "
    "substantive answer, say so briefly. Do not return only a source marker or an empty message."
)


def _empty_response_retry_messages(messages: list[dict]) -> list[dict]:
    """Append the retry instruction to the existing system message when present."""
    retry_messages = [dict(message) for message in messages]
    if retry_messages and retry_messages[0].get("role") == "system":
        existing = retry_messages[0].get("content") or ""
        retry_messages[0]["content"] = f"{existing.rstrip()}\n\n{_EMPTY_RESPONSE_RETRY_INSTRUCTION}"
    else:
        retry_messages.insert(0, {"role": "system", "content": _EMPTY_RESPONSE_RETRY_INSTRUCTION})
    return retry_messages


def _empty_response_fallback(messages: list[dict]) -> str:
    """Return a short, language-aware response when one retry cannot answer."""
    latest_user = next(
        (message.get("content") or "" for message in reversed(messages) if message.get("role") == "user"),
        "",
    )
    is_casual = (
        casual_message_policy(latest_user) is not None
        or normalize_casual_message(latest_user) in CASUAL_ACKNOWLEDGEMENTS
        or _is_thumbs_up_reaction(latest_user)
    )
    language = _acknowledgement_language(messages, latest_user) if is_casual else detect_language(latest_user) or "en"
    if language == "fr":
        if is_casual:
            return "Je suis là si vous souhaitez continuer."
        return "Je n'ai pas pu formuler de réponse. Veuillez réessayer."
    if is_casual:
        return "I'm here if you'd like to continue."
    return "I couldn't produce a response. Please try again."


def _fallback_stream_lines(template, fallback_text: str, extra: dict, model_name: str):
    """Build a complete SSE response around a short fallback message."""
    base = dict(template or {})
    base.setdefault("model", model_name)
    choices = base.get("choices") or [{"index": 0, "delta": {}, "finish_reason": "stop"}]
    original_choice = dict(choices[0])
    base["choices"] = [{**original_choice, "delta": {"content": fallback_text}, "finish_reason": None}]
    base["extra"] = {key: value for key, value in extra.items() if key != "retrieval_trace"}
    yield f"data: {json.dumps(base)}\n\n"

    finish = dict(template or base)
    finish.setdefault("model", model_name)
    finish_choice = dict((finish.get("choices") or [original_choice])[0])
    finish["choices"] = [{**finish_choice, "delta": {}, "finish_reason": "stop"}]
    finish["extra"] = dict(extra)
    yield f"data: {json.dumps(finish)}\n\n"
    yield "data: [DONE]\n\n"


def _targets_caller_endpoint(llm, payload: dict) -> bool:
    """Whether ``llm`` sends this request to the caller's own endpoint.

    Read defensively: a test double may not implement the port, and a mock's
    answer is truthy.
    """
    check = getattr(llm, "targets_caller_endpoint", None)
    return callable(check) and check(payload.get("metadata")) is True


def _retry_failure_level(exc: BaseException, *, caller_endpoint: bool = False) -> str:
    """ERROR when the provider failed, as when the retry dies after its first
    chunk ("Answer truncated"); WARNING when it refused the call or the endpoint
    was the caller's own. The fallback answer does not make a failure less of one.

    ``caller_endpoint`` covers what the client raises without ``caller_shaped``,
    such as a raw ``httpx`` error for a dropped connection; it does not cover a
    bug of OpenRag's own, such as one in the stream filter.
    """
    if getattr(exc, "caller_shaped", False):
        return "WARNING"
    if caller_endpoint and isinstance(exc, UPSTREAM_STREAM_FAILURES):
        return "WARNING"
    status = getattr(exc, "status_code", None)
    # A provider's 401/403 is OpenRag's key refused: a failure, like a 5xx.
    if isinstance(status, int) and 400 <= status < 500 and status not in (401, 403):
        return "WARNING"
    return "ERROR"


async def _retry_empty_response_stream(
    initial_stream,
    retry_stream_factory,
    *,
    fallback_text: str,
    fallback_extra: dict,
    model_name: str,
    caller_endpoint: bool = False,
):
    """Retry once after source filtering proves a completed answer is empty."""
    template = None
    extra = dict(fallback_extra)

    for attempt in range(2):
        buffered: list[str] = []
        answer_started = False
        saw_done = False
        saw_non_text_output = False
        saw_truncated = False
        last_finish_reason = None

        try:
            stream = initial_stream if attempt == 0 else retry_stream_factory()
            async with aclosing(stream):
                async for line in stream:
                    if answer_started:
                        yield line
                        continue

                    buffered.append(line)
                    if not line.startswith("data:"):
                        continue
                    data_text = line[len("data:") :].strip()
                    if data_text == "[DONE]":
                        saw_done = True
                        break

                    try:
                        data = json.loads(data_text)
                    except json.JSONDecodeError:
                        # Filtered streams should be valid SSE JSON; pass unexpected
                        # events through instead of treating them as an empty answer.
                        answer_started = True
                        for buffered_line in buffered:
                            yield buffered_line
                        buffered.clear()
                        continue

                    event_extra = data.get("extra")
                    if isinstance(event_extra, dict) and event_extra:
                        extra = dict(event_extra)
                        saw_truncated = saw_truncated or event_extra.get("truncated") is True

                    choices = data.get("choices") or []
                    if not choices:
                        continue
                    template = data
                    choice = choices[0]
                    delta = choice.get("delta", {}) or {}
                    content = delta.get("content", "") or ""
                    if choice.get("finish_reason") is not None:
                        last_finish_reason = choice["finish_reason"]
                    if delta.get("tool_calls") or delta.get("function_call") or delta.get("refusal"):
                        saw_non_text_output = True
                    if (isinstance(content, str) and content.strip()) or saw_non_text_output:
                        answer_started = True
                        for buffered_line in buffered:
                            yield buffered_line
                        buffered.clear()
        except Exception as exc:
            if answer_started or attempt == 0:
                raise
            logger.opt(exception=exc).log(
                _retry_failure_level(exc, caller_endpoint=caller_endpoint),
                "Empty-response stream retry failed; returning a short fallback",
                error=str(exc),
            )
            fallback_extra = {**extra, "truncated": True}
            for fallback_line in _fallback_stream_lines(template, fallback_text, fallback_extra, model_name):
                yield fallback_line
            return

        if answer_started:
            return
        if attempt == 0 and saw_truncated:
            for buffered_line in buffered:
                yield buffered_line
            return
        if attempt == 0 and saw_done and not saw_truncated and last_finish_reason in (None, "stop"):
            continue

        if last_finish_reason not in (None, "stop", "length"):
            for buffered_line in buffered:
                yield buffered_line
            return

        if attempt == 1 and saw_truncated:
            extra = {**extra, "truncated": True}
        if last_finish_reason == "length":
            extra = {**extra, "truncated": True}
        for fallback_line in _fallback_stream_lines(template, fallback_text, extra, model_name):
            yield fallback_line
        return


def _json_slice(text: str) -> str:
    """Best-effort extract the first JSON object from an LLM response."""
    start = text.find("{")
    end = text.rfind("}")
    return text[start : end + 1] if start != -1 and end > start else text


def _history_window(messages: list[dict], depth: int) -> list[dict]:
    """The last *depth* messages, widened to the latest message of the user.

    A conversation may end with the results of tool calls (an agentic loop):
    the request of the user they serve stays in the window, and the window
    never opens on a ``tool`` message cut from the assistant turn that called
    it.
    """
    start = max(0, len(messages) - depth)
    latest_user = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if latest_user is not None and latest_user < start:
        start = latest_user
    while start < len(messages) and messages[start].get("role") == "tool":
        start += 1
    return messages[start:]


def _latest_user_query(messages: list[dict]) -> str:
    """Return the latest user text without retaining any other message content."""
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content")
            return content if isinstance(content, str) else ""
    return ""


def _summary_doc(chunk, summary: str):
    """A summarised copy of a LangChain Document (page_content replaced)."""
    return chunk.__class__(page_content=summary, metadata=chunk.metadata)


def _split_leading_system_prompt(raw_messages: list[dict], truncated: list[dict]) -> tuple[str | None, list[dict]]:
    """Pull a client-pinned leading system prompt out of ``raw_messages``.

    A leading run of ``role="system"`` messages in ``raw_messages`` (the
    untruncated payload) is a pinned instruction, not a chat turn. ``truncated``
    is a tail slice of ``raw_messages`` (``raw_messages[-depth:]``), so only the
    portion of that leading run still inside the tail is stripped from it — a
    system message elsewhere in history that merely lands first after
    chat_history_depth truncation is never mistaken for the pin and dropped.

    ``content`` is read defensively: ``OpenAIMessage`` allows a null/absent
    content (the assistant turn carrying ``tool_calls``), and the router dumps
    with ``exclude_none=True``, so the key is genuinely optional. A content-free
    system message still counts toward the leading run — it is stripped from the
    history like its siblings — it just contributes nothing to the pin.
    """
    parts: list[str] = []
    i = 0
    while i < len(raw_messages) and raw_messages[i]["role"] == "system":
        content = raw_messages[i].get("content")
        if content:
            parts.append(content)
        i += 1

    offset = len(raw_messages) - len(truncated)
    strip = max(0, i - offset)

    return ("\n\n".join(parts) if parts else None), truncated[strip:]


def _extract_attachment_ids(metadata: dict) -> list[str]:
    """file_ids from ``metadata.attachments = [{"id": ...}, ...]``; malformed payloads dropped."""
    raw = metadata.get("attachments")
    if not isinstance(raw, list):
        return []
    return [a["id"] for a in raw if isinstance(a, dict) and isinstance(a.get("id"), str) and a["id"]]


def _within_workspace(attachment_ids: list[str], workspace_file_ids: list[str]) -> list[str]:
    """Order-preserving, deduplicated subset of ``attachment_ids`` allowed by the workspace."""
    allowed = set(workspace_file_ids)
    return list(dict.fromkeys(fid for fid in attachment_ids if fid in allowed))


def _dedupe_web(web_lists: list[list]) -> list:
    seen: set[str] = set()
    out: list = []
    for r in (r for lst in web_lists for r in lst):
        url = normalize_web_url(r.url)
        if url is not None and url not in seen:
            r.url = url
            seen.add(url)
            out.append(r)
    return out


def _documents_context(docs: list, *, any_retrieved: bool) -> str:
    """*docs* as numbered ``[Source N]`` blocks.

    Empty when retrieval found documents but none fit the prompt, and the
    no-document message when it found none.
    """
    if not docs and any_retrieved:
        return ""
    return format_context(
        [doc.page_content for doc in docs],
        max_context_tokens=None,
        length_function=get_num_tokens(),
        headers=[describe_source(doc.metadata) for doc in docs],
    )[0]


def _messages_tokens(messages: list[dict]) -> int:
    """Tokens a chat message list takes, counted as the router's preflight does."""
    length_function = get_num_tokens()
    return sum(message_tokens(message, length_function) for message in messages)


def _sampling(payload: dict, key: str = "messages") -> dict:
    """Sampling kwargs handed to the core LLM (everything but the body).

    Mirrors the legacy ``_LLMShim``: strip the transport keys; the core
    ``VLLMClient`` consumes ``metadata`` (llm_override) and the rest as
    OpenAI sampling params.
    """
    drop = {key, "stream", "model"}
    return {k: v for k, v in payload.items() if k not in drop}


def _is_structured_output(payload: dict) -> bool:
    """Structured output cannot carry the plain-text citation marker."""
    response_format = payload.get("response_format")
    return isinstance(response_format, dict) and response_format.get("type") in {"json_object", "json_schema"}


def _build_extra_payload(
    sources: list,
    citations: set[int] | None,
    all_sources: list | None,
    *,
    include_all_retrieved: bool,
) -> dict:
    """Shared ``extra`` shape for ``chat``/``complete`` (mirrors
    ``stream_with_source_filtering``'s payload, minus the streaming-only
    ``truncated`` flag) so the three response paths can't drift apart.
    """
    filtered = filter_sources_by_citations(sources, citations)
    payload = {
        "sources": filtered,
        "presented_sources": sources,
        "cited_sources": filtered if citations is not None else [],
        "citations_reported": citations is not None,
    }
    if include_all_retrieved:
        payload["all_retrieved_sources"] = all_sources
    return payload


__all__ = ["QueryService", "RAGMODE"]
