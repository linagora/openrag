"""Model endpoint configuration — LLM, VLM, embedder, semaphore settings."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal

from pydantic import Field, field_validator

from .base import ConfigMixin

LLM_OVERRIDE_ENDPOINT_ENV = "LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT"


def custom_endpoint_override_enabled() -> bool:
    """Is a client-supplied ``llm_override.base_url`` honored at all?

    Off by default: enabling it lets any authenticated caller make the server POST
    to an arbitrary host (SSRF). Only the request *shape* is constrained — see
    ``VLLMClient._resolve_endpoint_override``.

    Lives here rather than in ``services.inference`` because the API layer reads it
    too and ``api -> services`` is a forbidden import direction. Read on demand so
    a test or a reloaded worker sees the current environment.
    """
    return os.getenv(LLM_OVERRIDE_ENDPOINT_ENV, "false").strip().lower() == "true"


def client_llm_override(metadata: object) -> Mapping[str, object]:
    """Read ``metadata.llm_override`` as a mapping, or ``{}``.

    Only the *outer* ``metadata`` is schema-validated, so ``{"llm_override":
    "gpt-4o"}`` is a valid request whose ``.get(...)`` would raise
    ``AttributeError`` — a 500. A non-mapping override counts as absent.
    """
    if not isinstance(metadata, Mapping):
        return {}
    override = metadata.get("llm_override")
    return override if isinstance(override, Mapping) else {}


class LLMParamsConfig(ConfigMixin):
    """Shared parameters for LLM/VLM endpoints."""

    temperature: float = 0.1
    timeout: int = 60
    max_retries: int = 2
    # Default OFF: OpenRAG doesn't consume logprobs, and requesting them
    # unsolicited breaks streaming on some OpenAI-compatible backends (e.g. a
    # LiteLLM proxy crashes serializing the final chunk's ChoiceLogprobs). API
    # clients that want logprobs opt in per request (see OpenAIChatCompletionRequest).
    logprobs: bool = False
    enable_thinking: bool | None = None


class LLMConfig(LLMParamsConfig):
    """LLM endpoint configuration."""

    base_url: str = ""
    model: str = ""
    api_key: str = Field(default="", repr=False)


class VLMConfig(LLMParamsConfig):
    """Vision-Language Model endpoint configuration."""

    base_url: str = ""
    model: str = ""
    api_key: str = Field(default="", repr=False)
    # Captioning large images through a shared/slow VLM endpoint routinely
    # takes longer than a chat completion, so this is independently tunable
    # (VLM_TIMEOUT) rather than silently inheriting the int llm.timeout.
    timeout: float = 60.0


class EmbedderConfig(ConfigMixin):
    """Embedding model endpoint configuration."""

    # The client the env-seeded embedder endpoint runs, its ``implementation``.
    # Env: EMBEDDER_PROVIDER.
    provider: Literal["vllm", "ollama", "tei"] = "vllm"
    model_name: str = "Qwen/Qwen3-Embedding-0.6B"
    base_url: str = "http://vllm:8000/v1"
    api_key: str = Field(default="EMPTY", repr=False)
    # 2047 (just below the 2048 boundary): the embedder sends
    # truncate_prompt_tokens = max_model_len - 1, avoiding the Qwen3-Embedding
    # context-boundary hang (vllm-project/vllm#29496).
    max_model_len: int = Field(default=2047, gt=0)
    # Constrained > 0: a bad env var should fail at config load, not silently
    # degrade into surprising runtime behavior (VLLMEmbedder rewrites a
    # non-positive batch_size/embed_concurrency to 1 and would pass a <= 0
    # timeout straight into httpx).
    timeout: float = Field(default=120.0, gt=0)
    # A search embeds the user's query while they wait, so it gets a budget of
    # its own: this timeout and one retry, instead of `timeout` and two (#1078).
    query_timeout: float = Field(default=30.0, gt=0)
    # Big documents are embedded in slices of `batch_size`, at most
    # `embed_concurrency` requests in flight per document (not per process),
    # to stay within the timeout above.
    batch_size: int = Field(default=32, gt=0)
    embed_concurrency: int = Field(default=4, gt=0)

    @field_validator("provider", mode="before")
    @classmethod
    def _openai_is_vllm(cls, value: object) -> object:
        # ``openai`` was this field's default while nothing read it; a config
        # that still says so means the OpenAI-compatible client, ``vllm``.
        return "vllm" if value == "openai" else value


class SemaphoreConfig(ConfigMixin):
    """Concurrency limits for calls to the shared model endpoints.

    ``llm_semaphore`` and ``vlm_semaphore`` bound both backends. The other
    three apply only without Ray (``INDEXING_BACKEND=queue``), where each
    process takes its permits from a ``ConcurrencyLimiter``
    (``services/inference/concurrency_budgets.py``).
    """

    #: LLM calls in flight. With Ray: indexing and chat's map-reduce together.
    #: Without: chat's map-reduce only (``llm_chat``). Env: LLM_SEMAPHORE.
    llm_semaphore: int = 10
    #: Image captions in flight. Env: VLM_SEMAPHORE.
    vlm_semaphore: int = 10
    #: Indexing's LLM calls in flight (contextualization, topic tags) without
    #: Ray: ``llm_indexing``, its own budget so a batch never holds the permits
    #: chat waits for. ``None`` takes ``llm_semaphore``. Env: LLM_INDEXING_CONCURRENCY.
    llm_indexing_concurrency: int | None = Field(default=None, ge=1)
    #: Indexing's embedding batches in flight across every file, without Ray
    #: (``embed_indexing``). ``None`` is no limit, as with Ray: set it when the
    #: embedder is small and shared with chat's query embeddings, which never
    #: take a permit. Env: EMBEDDER_GLOBAL_CONCURRENCY.
    embedder_global_concurrency: int | None = Field(default=None, ge=1)
    #: How many pods share each budget above at full scale, without Ray. Each
    #: process takes ``max(1, budget // limiter_pods)``, so the pods of one
    #: Deployment send at most the budget when no more than ``limiter_pods`` of
    #: them run, unless ``limiter_pods`` exceeds the budget: each pod still takes
    #: 1 (a warning at startup). The deployment sets it per Deployment: the API's
    #: maximum replicas on the API, the sum of the worker lanes' maximum replicas
    #: on a worker, each counting the extra pods of a rolling update. Each
    #: Deployment divides its own budgets, so a budget both use (``vlm``:
    #: ``extractText`` on the API) reaches the endpoint twice: give the two
    #: Deployments values that add up to its limit.
    #: Env: CONCURRENCY_LIMITER_PODS.
    limiter_pods: int = Field(default=1, ge=1)


class LanguageDetectionConfig(ConfigMixin):
    """fast-langdetect model used to detect the language of queries and documents.

    ``lite`` ships inside the package and needs no network access. ``full``
    and ``auto`` download the larger model on first use; it is more accurate
    than ``lite`` on very short text.
    """

    model: Literal["lite", "full", "auto"] = "lite"


class LLMContextConfig(ConfigMixin):
    """Token budget settings for LLM context."""

    max_llm_context_size: int = 8192
    max_output_tokens: int = 1024
