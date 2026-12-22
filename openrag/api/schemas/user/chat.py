import math
from typing import Any, Literal

from core.chat.answer import is_structured_output
from core.models.chat import RagMode, check_agentic_request, parse_rag_mode
from core.utils import consts
from pydantic import BaseModel, ConfigDict, Field, model_validator

# Built from the constant rather than spelled out, so renaming the prefix (as
# ``ragondin-`` -> ``openrag-`` already once did) cannot leave the docs pointing
# at a model name the router no longer resolves.
_EXAMPLE_MODEL = f"{consts.PARTITION_PREFIX}<partition>"

# Each multiplies what one request generates.
_MAX_COMPLETIONS = 8
_COMPLETION_COUNT_FIELDS = ("n", "best_of")
# Each sets how long the answer may be.
OUTPUT_LENGTH_FIELDS = ("max_tokens", "max_completion_tokens")


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _check_extra_body(extra_body: Any) -> None:
    """Apply the request's own bounds to the same fields inside ``extra_body``.

    Extra fields are forwarded to the LLM, and a LiteLLM proxy spreads
    ``extra_body`` into the provider call, so a field nested there counts as
    much as a top-level one.
    """
    if extra_body is None:
        return
    if not isinstance(extra_body, dict):
        raise ValueError("extra_body must be an object")
    for field in _COMPLETION_COUNT_FIELDS:
        value = extra_body.get(field)
        if value is not None and not (_is_count(value) and value <= _MAX_COMPLETIONS):
            raise ValueError(f"extra_body.{field} must be an integer from 1 to {_MAX_COMPLETIONS}")
    for field in OUTPUT_LENGTH_FIELDS:
        value = extra_body.get(field)
        if value is not None and not _is_count(value):
            raise ValueError(f"extra_body.{field} must be a positive integer")


def requested_output_tokens(request: BaseModel) -> int | None:
    """The longest answer *request* asks for, wherever it sets that, or ``None``."""
    extra_body = (request.model_extra or {}).get("extra_body") or {}
    values = [getattr(request, field, None) for field in OUTPUT_LENGTH_FIELDS]
    values += [extra_body.get(field) for field in OUTPUT_LENGTH_FIELDS]
    counts = [value for value in values if _is_count(value)]
    return max(counts) if counts else None


class OpenAIMessage(BaseModel):
    # Allow to have extra openAI attributes, like  `tool_calls`,
    # `function_call`, etc. Pydantic's default `extra="ignore"`
    # drops them.
    #
    # `extra="allow"` renders as `additionalProperties: true`, which makes
    # Swagger UI invent an `"additionalProp1": {}` key in the body it generates
    # for "Try it out". Extra keys are forwarded verbatim to the downstream
    # OpenAI-compatible provider, so that generated body 400s as soon as it is
    # copied into curl. Every model here therefore pins an explicit `examples`
    # entry, which Swagger UI renders in place of its own guess.
    model_config = ConfigDict(
        extra="allow",
        json_schema_extra={"examples": [{"role": "user", "content": "What is OpenRag?"}]},
    )

    role: Literal["user", "assistant", "system", "tool", "developer"]

    # content can be None when using `tool_calls`
    content: str | None = None


class OpenAIChatCompletionRequest(BaseModel):
    # Accept and forward vendor-specific OpenAI params. See `OpenAIMessage` for
    # why an example is pinned; here it also keeps Swagger UI from filling the
    # unset optionals with placeholders that are *valid* JSON but invalid
    # requests -- `max_tokens: 0` (rejected here, minimum is 1) and
    # `logprobs: true` / `top_logprobs: 0` (opt-in only). The example
    # omits every field that should stay omitted, so it is copy-pasteable.
    model_config = ConfigDict(
        extra="allow",
        json_schema_extra={
            "examples": [
                {
                    "model": _EXAMPLE_MODEL,
                    "messages": [{"role": "user", "content": "What is OpenRag?"}],
                    "temperature": 0.3,
                    "top_p": 1.0,
                    "stream": False,
                    "metadata": {
                        "use_map_reduce": False,
                        "spoken_style_answer": False,
                        "websearch": False,
                        "include_all_retrieved_sources": False,
                        "include_retrieval_trace": False,
                        "compare_original_query": False,
                        "bypass_query_contextualization": False,
                        "require_retrieval": False,
                    },
                }
            ]
        },
    )

    model: str | None = Field(None, description="model name")
    messages: list[OpenAIMessage]
    temperature: float | None = Field(0.3)
    top_p: float | None = Field(1.0)
    stream: bool | None = Field(False)
    # Deliberately left unset rather than defaulted here: this schema is parsed
    # before the request's partition (and therefore the answering LLM endpoint)
    # is known, so a default_factory could only ever read the *default*
    # endpoint's budget — capping a partition whose own chat_llm endpoint allows
    # more. The router fills it from the resolved endpoint via
    # ``api.dependencies.token_budget.apply_default_max_tokens`` once the partition is known.
    max_tokens: int | None = Field(None, ge=1)
    logprobs: bool | None = Field(False)
    top_logprobs: int | None = Field(None)
    # Bounded like the completions request: extra fields are passed through to
    # the LLM, so an unbounded n or best_of would multiply one request's
    # generation cost. Unset, they are not sent at all.
    n: int | None = Field(None, ge=1, le=_MAX_COMPLETIONS)
    best_of: int | None = Field(None, ge=1, le=_MAX_COMPLETIONS)
    # Counted in the output budget like max_tokens: vLLM prefers it when both are set.
    max_completion_tokens: int | None = Field(None, ge=1)
    response_format: dict[str, Any] | None = Field(
        None,
        examples=[{"type": "json_object"}],
        description="OpenAI response_format, e.g. {'type': 'json_object'} or "
        "{'type': 'json_schema', 'json_schema': {...}}. Forwarded to the LLM. "
        "Note: forcing JSON output on a partition (RAG) query suppresses the "
        "inline [Sources: N] citations, so all retrieved sources are returned.",
    )
    metadata: dict[str, Any] | None = Field(
        {
            "use_map_reduce": False,
            "spoken_style_answer": False,
            "websearch": False,
            "llm_override": None,
            "include_all_retrieved_sources": False,
            "include_retrieval_trace": False,
            "compare_original_query": False,
            "bypass_query_contextualization": False,
            "require_retrieval": False,
        },
        description=(
            "Extra custom parameters. 'require_retrieval' (default false; enabled only by JSON true) "
            "forces retrieval even for a casual or normalized-empty partition-backed chat message. "
            "Other partition-backed chat messages retrieve by default. Only allowlisted casual messages skip "
            "retrieval. Ambiguous, mixed, and factual "
            "messages retrieve, and an empty generated query falls back to the latest user message. Casual messages "
            "that are not forced use a direct response. Search scope and "
            "filters remain in effect; matching sources are not guaranteed. Has no effect in direct LLM mode. "
            "Supports an 'llm_override' object with an optional 'model' "
            "to override the downstream model name; its 'base_url' and 'api_key' are honored only "
            "when the deployment sets LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT, and ignored otherwise. "
            "'include_all_retrieved_sources' (default false) adds the full, unfiltered retrieval "
            "set to the response's extra.all_retrieved_sources — off by default since it can be "
            "large; opt in only for debugging/evaluation."
            " 'include_retrieval_trace' (default false) adds bounded retrieval telemetry, including the original and "
            "rewritten query text but excluding document content, to extra. "
            "'compare_original_query' runs an isolated original-query retrieval only when tracing is enabled; "
            "it never changes the documents used for the answer. "
            "'bypass_query_contextualization' skips query rewriting for a traced, explicitly required retrieval; "
            "it cannot be combined with 'compare_original_query'. "
            "'rag_mode' picks how a partition-backed request finds its sources: 'classic' (the default) runs "
            "the fixed contextualize, retrieve, answer pipeline; 'agentic' lets the model search and read the "
            "documents with tools, then answer. Any other value is rejected. A request without a partition runs "
            "the model directly in either mode. 'agentic' doesn't stream or return a trace yet, and refuses a "
            "request's own 'tools', 'websearch', 'use_map_reduce', 'spoken_style_answer', a JSON "
            "'response_format', and classic's query and retrieval diagnostics. 'agent_profile' names the agent "
            "it runs (the configured default otherwise); an unknown name is a 400. An 'agentic' request to a "
            "partition without 'temperature' gets its agent's."
        ),
    )

    @model_validator(mode="after")
    def _validate_rag_mode(self) -> "OpenAIChatCompletionRequest":
        # First of the validators, so an agentic request is told what the agent
        # doesn't do before it is told how classic's diagnostics combine.
        extra = self.model_extra or {}
        check_agentic_request(
            self.metadata or {},
            stream=bool(self.stream),
            client_tools=bool(extra.get("tools") or extra.get("functions")),
            structured_output=is_structured_output({"response_format": self.response_format}),
        )
        return self

    def leave_temperature_to_agent(self) -> None:
        """Drop the 0.3 default from an ``agentic`` request that sent no temperature: its agent's applies.

        The router calls it for a request to a partition only. The schema
        can't tell from inside a validator whether the request names the plain
        LLM model, which runs classic's ``direct`` step and keeps 0.3.
        """
        if (
            parse_rag_mode((self.metadata or {}).get("rag_mode")) is RagMode.AGENTIC
            and "temperature" not in self.model_fields_set
        ):
            self.temperature = None

    @model_validator(mode="after")
    def _ignore_top_logprobs_without_logprobs(self) -> "OpenAIChatCompletionRequest":
        # OpenAI semantics: `top_logprobs` only applies when `logprobs` is
        # enabled. Mirror that by silently dropping it otherwise (rather than
        # raising) — stays OpenAI-compatible while never forwarding an invalid
        # pair to strict downstream providers that reject `top_logprobs` unless
        # `logprobs` is true. Dropped to None so model_dump(exclude_none=True)
        # omits it entirely.
        if self.top_logprobs is not None and not self.logprobs:
            self.top_logprobs = None
        return self

    @model_validator(mode="after")
    def _bound_extra_body(self) -> "OpenAIChatCompletionRequest":
        _check_extra_body((self.model_extra or {}).get("extra_body"))
        return self

    @model_validator(mode="after")
    def _validate_contextualization_bypass(self) -> "OpenAIChatCompletionRequest":
        metadata = self.metadata or {}
        if metadata.get("compare_original_query") is True and metadata.get("include_retrieval_trace") is not True:
            raise ValueError("compare_original_query requires include_retrieval_trace")
        if metadata.get("bypass_query_contextualization") is not True:
            return self
        if metadata.get("include_retrieval_trace") is not True:
            raise ValueError("bypass_query_contextualization requires include_retrieval_trace")
        if metadata.get("require_retrieval") is not True:
            raise ValueError("bypass_query_contextualization requires require_retrieval")
        if metadata.get("compare_original_query") is True:
            raise ValueError("bypass_query_contextualization cannot be combined with compare_original_query")
        return self

    @model_validator(mode="after")
    def _validate_retrieval_diagnostic_overrides(self) -> "OpenAIChatCompletionRequest":
        metadata = self.metadata or {}
        keys = {
            "retrieval_similarity_threshold",
            "retrieval_top_k",
            "retrieval_disable_reranker",
            "retrieval_disable_expansion",
        }
        supplied = keys.intersection(metadata)
        if not supplied:
            return self

        threshold = metadata.get("retrieval_similarity_threshold")
        if threshold is not None:
            if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
                raise ValueError("retrieval_similarity_threshold must be a number")
            try:
                value = float(threshold)
            except OverflowError:  # an integer too large for a float
                value = math.inf
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("retrieval_similarity_threshold must be between 0 and 1")

        top_k = metadata.get("retrieval_top_k")
        if top_k is not None and (isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 1000):
            raise ValueError("retrieval_top_k must be an integer between 1 and 1000")

        disable_keys = ("retrieval_disable_reranker", "retrieval_disable_expansion")
        for key in disable_keys:
            if metadata.get(key) is not None and not isinstance(metadata[key], bool):
                raise ValueError(f"{key} must be a boolean")

        active = threshold is not None or top_k is not None or any(metadata.get(key) is True for key in disable_keys)
        if not active:
            return self
        if metadata.get("include_retrieval_trace") is not True:
            raise ValueError("retrieval diagnostic overrides require include_retrieval_trace")
        if metadata.get("require_retrieval") is not True:
            raise ValueError("retrieval diagnostic overrides require require_retrieval")
        if metadata.get("websearch") is True:
            raise ValueError("retrieval diagnostic overrides cannot be combined with websearch")
        return self


class OpenAICompletionRequest(BaseModel):
    # Mirrors OpenAIChatCompletionRequest, including the pinned example that
    # keeps Swagger UI from generating an unusable body.
    model_config = ConfigDict(
        extra="allow",
        json_schema_extra={
            "examples": [
                {
                    "model": _EXAMPLE_MODEL,
                    "prompt": "What is OpenRag?",
                    "temperature": 0.3,
                    "top_p": 1.0,
                    "stream": False,
                    "metadata": {
                        "spoken_style_answer": False,
                        "include_all_retrieved_sources": False,
                        "require_retrieval": False,
                    },
                }
            ]
        },
    )

    model: str | None = Field(None, description="model name")
    prompt: str
    # Bound n/best_of: each multiplies generation cost, so leaving them unbounded
    # lets one request fan out into a resource-exhaustion amplifier.
    best_of: int | None = Field(1, ge=1, le=_MAX_COMPLETIONS)
    echo: bool | None = Field(False)
    frequency_penalty: float | None = Field(0.0)
    logit_bias: dict | None = Field(None)
    logprobs: int | None = Field(None)
    # Deliberately left unset rather than defaulted here: this schema is parsed
    # before the request's partition (and therefore the answering LLM endpoint)
    # is known, so a default_factory could only ever read the *default*
    # endpoint's budget — capping a partition whose own chat_llm endpoint allows
    # more. The router fills it from the resolved endpoint via
    # ``api.dependencies.token_budget.apply_default_max_tokens`` once the partition is known.
    max_tokens: int | None = Field(None, ge=1)
    # Counted in the output budget like max_tokens: vLLM prefers it when both are set.
    max_completion_tokens: int | None = Field(None, ge=1)
    n: int | None = Field(1, ge=1, le=_MAX_COMPLETIONS)
    presence_penalty: float | None = Field(0.0)
    seed: int | None = Field(None)
    stop: list[str] | None = Field(None)
    stream: bool | None = Field(False)
    temperature: float | None = Field(0.3)
    top_p: float | None = Field(1.0)
    metadata: dict[str, Any] | None = Field(
        {
            "spoken_style_answer": False,
            "llm_override": None,
            "include_all_retrieved_sources": False,
            "require_retrieval": False,
        },
        description=(
            "Extra custom parameters. 'require_retrieval' (default false; enabled only by JSON true) "
            "makes partition-backed text completions retrieve when the contextualizer would otherwise skip, "
            "using the original prompt as the fallback query. Unlike chat, text completions remain opt-in when "
            "the contextualizer skips retrieval. Search scope and filters remain in effect; matching sources "
            "are not guaranteed. Has no effect in direct LLM mode. "
            "Supports an 'llm_override' object with an optional 'model' "
            "to override the downstream model name; its 'base_url' and 'api_key' are honored only "
            "when the deployment sets LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT, and ignored otherwise. "
            "'include_all_retrieved_sources' (default false) adds the full, unfiltered retrieval "
            "set to the response's extra.all_retrieved_sources — off by default since it can be "
            "large; opt in only for debugging/evaluation. "
            "'rag_mode' accepts only 'classic', the default: 'agentic' is for chat completions."
        ),
    )

    @model_validator(mode="after")
    def _validate_rag_mode(self) -> "OpenAICompletionRequest":
        if parse_rag_mode((self.metadata or {}).get("rag_mode")) is RagMode.AGENTIC:
            raise ValueError("rag_mode 'agentic' is for chat completions: a text completion runs 'classic'.")
        return self

    @model_validator(mode="after")
    def _bound_extra_body(self) -> "OpenAICompletionRequest":
        _check_extra_body((self.model_extra or {}).get("extra_body"))
        return self
