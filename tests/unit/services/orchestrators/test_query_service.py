"""Unit tests for :class:`QueryService` (Phase 8C.2).

The Ray-backed LLM semaphore and the model-file-backed language detector
are monkeypatched (both are infra concerns exercised in integration, not
here). Retrieval is faked; the real ``format_context`` /
``stream_with_source_filtering`` helpers run against real ``Chunk`` →
``Document`` conversions.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
import services.orchestrators.query_service as qs
from core.config import load_config
from core.config.retrieval_pipeline import RetrievalPipelineConfig
from core.models.chunk import Chunk
from core.models.query import Query, SearchQueries
from core.models.retrieval_trace import TraceCandidate
from core.models.workspace import WorkspaceScope
from core.prompts import EMPTY_CONTEXT_MESSAGE
from core.retrieval.trace import RetrievalDiagnosticsContext, RetrievalTraceBuilder
from core.utils.exceptions import (
    ContextWindowExceededError,
    InferenceConnectionError,
    InferenceError,
    WorkspaceNotFoundError,
)
from services.orchestrators.query_service import QueryService

# Real prompt-template config (dir + key->filename mapping) so QueryService
# can load its system / contextualizer / spoken-style templates from disk.
_PROMPT_CFG = load_config()


class _EmptyPromptRepo:
    """No DB rows → PromptService.resolve_prompt falls back to the disk seed,
    preserving the pre-DB behaviour these tests assert."""

    async def get_by_name(self, prompt_type, name):
        return None

    async def get_default(self, prompt_type):
        return None


def _disk_prompt_service():
    from services.orchestrators.prompt_service import PromptService

    return PromptService(prompt_repo=_EmptyPromptRepo(), config=_PROMPT_CFG)


@pytest.fixture(autouse=True)
def _patch_infra(monkeypatch):
    @asynccontextmanager
    async def _noop_sem():
        yield

    monkeypatch.setattr(qs, "get_llm_semaphore", _noop_sem)
    monkeypatch.setattr(qs, "detect_language", lambda _t, **_kwargs: "en")


class FakeLLM:
    def __init__(self, *, chat_responses=None, gen_text="answer", stream_lines=None, stream_sequences=None):
        self._chat_responses = list(chat_responses or [])
        self._gen_text = gen_text
        self._stream_lines = stream_lines or ['data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', "data: [DONE]\n\n"]
        self._stream_sequences = [list(sequence) for sequence in (stream_sequences or [])]
        self.chat_calls: list = []
        self.generate_calls: list = []
        self.stream_calls: list = []

    async def chat(self, messages, **kwargs):
        self.chat_calls.append((messages, kwargs))
        if self._chat_responses:
            content = self._chat_responses.pop(0)
        else:
            content = "final answer"
        if isinstance(content, Exception):
            raise content
        if isinstance(content, dict):
            message = {"content": content.get("content", "")}
            for key in ("tool_calls", "function_call", "refusal"):
                if key in content:
                    message[key] = content[key]
            return {"choices": [{"message": message, "finish_reason": content.get("finish_reason")}]}
        return {"choices": [{"message": {"content": content}}]}

    async def generate(self, prompt, **kwargs):
        self.generate_calls.append((prompt, kwargs))
        return {"choices": [{"text": self._gen_text}]}

    async def stream_chat(self, messages, **kwargs):
        self.stream_calls.append((messages, kwargs))
        lines = self._stream_sequences.pop(0) if self._stream_sequences else self._stream_lines
        for line in lines:
            if isinstance(line, Exception):
                raise line
            yield line


class FakeRetrieval:
    def __init__(self, chunks=None):
        self._chunks = chunks if chunks is not None else [Chunk(id="c1", text="ctx", metadata={"_id": "c1"})]
        self.retrieve_multi_calls: list[dict] = []
        self.retrieve_per_query_calls: list[dict] = []

    async def retrieve_multi(self, **kwargs):
        self.retrieve_multi_calls.append(kwargs)
        return list(self._chunks)

    async def retrieve_per_query(self, *, queries, **kwargs):
        self.retrieve_per_query_calls.append({"queries": queries, **kwargs})
        return [list(self._chunks) for _ in queries]

    @staticmethod
    def configuration_fingerprint(_partitions):
        return "fake-fingerprint"

    @staticmethod
    def fuse(doc_lists, top_k=None, trace=None):
        return doc_lists[0] if doc_lists else []


class FakeWeb:
    max_tokens = 2000

    def __init__(self, results=None):
        self._results = results or []
        self.calls: list[str] = []

    async def search(self, query):
        self.calls.append(query)
        return list(self._results)


class FakeWorkspace:
    def __init__(self, scope=None, existing=None):
        self._scope = scope
        # None => every requested file_id is indexed in any partition (default);
        # dict {partition: set(file_ids)} => partition-scoped existence.
        self._existing = existing

    async def get_workspace(self, partition, wid):
        return None

    async def resolve_scope(self, workspace_id, allowed_partitions):
        return self._scope

    async def get_existing_file_ids(self, partition, file_ids):
        if self._existing is None:
            return list(file_ids)
        allowed = self._existing.get(partition, set())
        return [fid for fid in file_ids if fid in allowed]

    async def get_existing_file_ids_any_partition(self, file_ids):
        if self._existing is None:
            return list(file_ids)
        allowed = {fid for partition_ids in self._existing.values() for fid in partition_ids}
        return [fid for fid in file_ids if fid in allowed]


def _config(mode="SimpleRag"):
    return SimpleNamespace(
        rag=SimpleNamespace(mode=mode, chat_history_depth=4, max_contextualized_query_len=512),
        reranker=SimpleNamespace(top_k=5),
        chunker=SimpleNamespace(chunk_size=512),
        map_reduce=SimpleNamespace(initial_batch_size=2, expansion_batch_size=2, max_total_documents=4),
        paths=_PROMPT_CFG.paths,
        prompts=_PROMPT_CFG.prompts,
        partitions={},
        models=SimpleNamespace(llm={}),
        server=SimpleNamespace(assistant_name=""),
    )


def _svc(*, llm=None, retrieval=None, web=None, mode="SimpleRag", llm_factory=None, workspace=None) -> QueryService:
    return QueryService(
        retrieval_service=retrieval or FakeRetrieval(),
        llm=llm or FakeLLM(),
        config=_config(mode),
        web_search_service=web or FakeWeb(),
        workspace_service=workspace or FakeWorkspace(),
        prompt_service=_disk_prompt_service(),
        llm_factory=llm_factory,
    )


# --------------------------------------------------------------------------- #
# chat history depth resolution (per-partition override of the global default)
# --------------------------------------------------------------------------- #


def test_resolve_chat_history_depth_uses_partition_value():
    svc = _svc()  # global default = 4
    svc._config.partitions = {"p": SimpleNamespace(chat_history_depth=10)}
    assert svc._resolve_chat_history_depth(["p"]) == 10


def test_resolve_chat_history_depth_zero_inherits_global_default():
    # 0 means "inherit" — never reaches the messages[-depth:] slice (where 0
    # would select the entire history).
    svc = _svc()
    svc._config.partitions = {"p": SimpleNamespace(chat_history_depth=0)}
    assert svc._resolve_chat_history_depth(["p"]) == 4


# --------------------------------------------------------------------------- #
# sources: the retrieval preset's top_n, within the model window
# --------------------------------------------------------------------------- #


def _partition_cfg(top_n: int | None = None, **fields) -> SimpleNamespace:
    """A partition config stand-in carrying what the source count and the chat path read, plus *fields*."""
    defaults = {"chat_llm": None, "chat_history_depth": 4, "generation_prompt_names": {}}
    return SimpleNamespace(retrieval=RetrievalPipelineConfig(top_n=top_n), **{**defaults, **fields})


def test_top_n_follows_the_partition_preset():
    svc = _svc()  # reranker.top_k = 5
    svc._config.partitions = {"p": _partition_cfg(top_n=15)}
    assert svc._resolve_top_n(["p"]) == 15


def test_unset_top_n_follows_reranker_top_k():
    svc = _svc()
    svc._config.partitions = {"p": _partition_cfg(top_n=None)}
    assert svc._resolve_top_n(["p"]) == 5


def test_top_n_takes_the_largest_across_partitions():
    svc = _svc()
    svc._config.partitions = {"small": _partition_cfg(top_n=15), "unset": _partition_cfg(top_n=None)}
    assert svc._resolve_top_n(["small", "unset"]) == 15
    assert svc._resolve_top_n(["all"]) == 15


def test_top_n_falls_back_to_reranker_top_k():
    svc = _svc()
    svc._config.partitions = {"p": _partition_cfg(top_n=15)}
    assert svc._resolve_top_n(None) == 5
    assert svc._resolve_top_n(["unknown"]) == 5


def test_empty_response_retry_instruction_uses_one_system_message():
    messages = [
        {"role": "system", "content": "Follow the existing answer instructions."},
        {"role": "user", "content": "ok"},
    ]

    retry_messages = qs._empty_response_retry_messages(messages)

    assert [message["role"] for message in retry_messages].count("system") == 1
    assert "Follow the existing answer instructions." in retry_messages[0]["content"]
    assert "previous response was empty" in retry_messages[0]["content"]
    assert messages[0]["content"] == "Follow the existing answer instructions."


def test_acknowledgement_prompt_does_not_assume_the_user_expressed_gratitude():
    prompt = qs.build_casual_response_prompt("acknowledgement", "en")

    assert "Acknowledge the user's response briefly" in prompt
    assert "current topic" in prompt
    assert "Do not imply that the user expressed gratitude." in prompt


def test_resolve_chat_history_depth_none_and_unknown_use_default():
    svc = _svc()
    svc._config.partitions = {"p": SimpleNamespace(chat_history_depth=9)}
    assert svc._resolve_chat_history_depth(None) == 4
    assert svc._resolve_chat_history_depth(["missing"]) == 4


def test_resolve_chat_history_depth_all_sentinel_uses_default():
    # "all" (openrag-all) reaches this layer un-expanded and is not a real
    # partition name → cross-partition query uses the global default, never a
    # per-partition value.
    svc = _svc()  # global default = 4
    svc._config.partitions = {"a": SimpleNamespace(chat_history_depth=10)}
    assert svc._resolve_chat_history_depth(["all"]) == 4


def test_resolve_chat_history_depth_multi_partition_takes_max_explicit():
    svc = _svc()
    svc._config.partitions = {
        "a": SimpleNamespace(chat_history_depth=6),
        "b": SimpleNamespace(chat_history_depth=2),
        "c": SimpleNamespace(chat_history_depth=0),  # inherits → ignored
    }
    assert svc._resolve_chat_history_depth(["a", "b", "c"]) == 6


@pytest.mark.parametrize("global_depth", [0, -1])
def test_default_chat_history_depth_clamps_invalid_global_config(global_depth):
    """RAGConfig.chat_history_depth carries no lower bound. Left unclamped, a
    misconfigured global depth of 0 would make messages[-0:] keep the *entire*
    history for chats with no partition (or the "all" sentinel) — the opposite
    of what this depth is meant to limit."""
    config = _config()
    config.rag.chat_history_depth = global_depth
    svc = QueryService(
        retrieval_service=FakeRetrieval(),
        llm=FakeLLM(),
        config=config,
        web_search_service=FakeWeb(),
        workspace_service=FakeWorkspace(),
        prompt_service=_disk_prompt_service(),
    )
    assert svc._default_chat_history_depth == 4
    assert svc._resolve_chat_history_depth(None) == 4


# --------------------------------------------------------------------------- #
# chat LLM resolution (per-partition chat_llm model-endpoint preset)
# --------------------------------------------------------------------------- #


def _partition(chat_llm=None, chat_history_depth=0):
    return _partition_cfg(chat_llm=chat_llm, chat_history_depth=chat_history_depth)


class RecordingFactory:
    def __init__(self, llms=None):
        self._llms = llms or {}
        self.calls: list[str] = []

    def __call__(self, name: str):
        self.calls.append(name)
        if name not in self._llms:
            raise KeyError(name)
        return self._llms[name]


def test_resolve_llm_uses_partition_preset():
    preset_llm = FakeLLM()
    factory = RecordingFactory({"mistral": preset_llm})
    svc = _svc(llm_factory=factory)
    svc._config.partitions = {"p": _partition(chat_llm="mistral")}
    assert svc.resolve_chat_request(["p"]).llm is preset_llm
    assert factory.calls == ["mistral"]


def test_resolve_llm_default_paths_use_the_catalog_default_endpoint():
    # No partition preset applies → resolve the catalog default endpoint
    # (is_default=True, exposed by the factory's "default" alias), NOT the
    # static env-built self._llm. Promoting a new default endpoint in the
    # catalog must take effect on the default chat path.
    static_llm, catalog_default = FakeLLM(), FakeLLM()
    factory = RecordingFactory({"default": catalog_default, "mistral": FakeLLM()})
    svc = _svc(llm=static_llm, llm_factory=factory)
    svc._config.partitions = {"p": _partition(chat_llm=None), "q": _partition(chat_llm="mistral")}
    assert svc.resolve_chat_request(None).llm is catalog_default  # direct/web-only mode
    assert svc.resolve_chat_request(["all"]).llm is catalog_default  # cross-partition sentinel
    assert svc.resolve_chat_request(["p"]).llm is catalog_default  # partition without a preset
    assert svc.resolve_chat_request(["missing"]).llm is catalog_default  # unknown partition
    assert factory.calls == ["default", "default", "default", "default"]


def test_resolve_llm_falls_back_to_static_llm_without_factory_or_catalog_default():
    # Last-resort static self._llm: no factory wired (unit tests), or the
    # factory has no "default" alias yet (catalog not seeded).
    static_llm = FakeLLM()
    no_factory = _svc(llm=static_llm)
    no_factory._config.partitions = {"q": _partition(chat_llm="mistral")}
    assert no_factory.resolve_chat_request(["q"]).llm is static_llm
    assert no_factory.resolve_chat_request(None).llm is static_llm

    empty_catalog = RecordingFactory()  # raises KeyError for "default"
    svc = _svc(llm=static_llm, llm_factory=empty_catalog)
    svc._config.partitions = {"p": _partition(chat_llm=None)}
    assert svc.resolve_chat_request(["p"]).llm is static_llm
    assert empty_catalog.calls == ["default"]


def test_resolve_llm_multi_partition_uses_preset_only_when_unanimous():
    catalog_default, preset_llm = FakeLLM(), FakeLLM()
    factory = RecordingFactory({"default": catalog_default, "mistral": preset_llm})
    svc = _svc(llm=FakeLLM(), llm_factory=factory)
    svc._config.partitions = {
        "a": _partition(chat_llm="mistral"),
        "b": _partition(chat_llm="mistral"),
        "c": _partition(chat_llm=None),  # unset → doesn't veto
        "d": _partition(chat_llm="llama"),
    }
    assert svc.resolve_chat_request(["a", "b", "c"]).llm is preset_llm  # unanimous among setters
    assert svc.resolve_chat_request(["a", "d"]).llm is catalog_default  # conflicting presets → catalog default


def test_default_llm_name_recovers_the_is_default_endpoint_name():
    # load_all() stores the is_default row's config under both its own name
    # and the "default" alias (same object) — _default_llm_name recovers the
    # real name by identity, so the logs name the endpoint that answered.
    svc = _svc(llm_factory=RecordingFactory())
    toy_cfg = SimpleNamespace(endpoint="http://toy-llm")
    svc._config.models.llm = {"base-llm": SimpleNamespace(endpoint="http://base"), "toy-llm": toy_cfg}
    svc._config.models.llm["default"] = toy_cfg  # alias points at the same object
    assert svc._default_llm_name() == "toy-llm"


def test_default_llm_name_returns_default_when_alias_absent():
    svc = _svc(llm_factory=RecordingFactory())
    svc._config.models.llm = {"base-llm": SimpleNamespace(endpoint="http://base")}
    assert svc._default_llm_name() == "default"


def test_resolve_llm_unknown_preset_falls_through_to_catalog_default():
    # chat_llm is not validated on assignment (the endpoint may be deleted
    # afterwards) — an unknown name must not fail the request; it falls through
    # to the catalog default endpoint, not the static env llm.
    static_llm, catalog_default = FakeLLM(), FakeLLM()
    factory = RecordingFactory({"default": catalog_default})  # "deleted" raises KeyError
    svc = _svc(llm=static_llm, llm_factory=factory)
    svc._config.partitions = {"p": _partition(chat_llm="deleted")}
    assert svc.resolve_chat_request(["p"]).llm is catalog_default
    assert factory.calls == ["deleted", "default"]


@pytest.mark.asyncio
async def test_chat_answers_with_partition_chat_llm():
    default_llm = FakeLLM()
    preset_llm = FakeLLM(chat_responses=["preset answer [Sources: none]"])
    svc = _svc(llm=default_llm, llm_factory=RecordingFactory({"mistral": preset_llm}))
    svc._config.partitions = {"p": _partition(chat_llm="mistral")}
    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {}},
        prepare_sources=lambda d, w: [],
        model_name="openrag-p",
    )
    assert out["choices"][0]["message"]["content"] == "preset answer"
    assert len(preset_llm.chat_calls) == 1
    assert default_llm.chat_calls == []  # SimpleRag: no query-gen call either


@pytest.mark.asyncio
async def test_chat_query_generation_uses_partition_chat_llm():
    # ChatBotRag contextualizes the query with an LLM call — that call must
    # go through the partition preset too, not just the final answer.
    default_llm = FakeLLM()
    query_json = json.dumps({"query_list": [{"query": "rewritten", "temporal_filters": None}]})
    preset_llm = FakeLLM(chat_responses=[query_json, "preset answer [Sources: none]"])
    svc = _svc(mode="ChatBotRag", llm=default_llm, llm_factory=RecordingFactory({"mistral": preset_llm}))
    svc._config.partitions = {"p": _partition(chat_llm="mistral")}
    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {}},
        prepare_sources=lambda d, w: [],
        model_name="openrag-p",
    )
    assert out["choices"][0]["message"]["content"] == "preset answer"
    assert len(preset_llm.chat_calls) == 2  # query generation + answer
    assert default_llm.chat_calls == []


# --------------------------------------------------------------------------- #
# generate_query
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_generate_query_simplerag_uses_last_message():
    sq = await _svc(mode="SimpleRag").generate_query([{"role": "user", "content": "what is X?"}])
    assert [q.query for q in sq.query_list] == ["what is X?"]


@pytest.mark.asyncio
async def test_generate_query_chatbotrag_parses_json():
    payload = json.dumps({"query_list": [{"query": "rewritten", "temporal_filters": None}]})
    svc = _svc(llm=FakeLLM(chat_responses=[payload]), mode="ChatBotRag")
    sq = await svc.generate_query([{"role": "user", "content": "hi"}])
    assert sq.query_list[0].query == "rewritten"
    assert sq.requires_retrieval is True


@pytest.mark.asyncio
async def test_generate_query_chatbotrag_can_skip_retrieval():
    payload = json.dumps({"intent": "capability", "requires_retrieval": False, "query_list": []})
    svc = _svc(llm=FakeLLM(chat_responses=[payload]), mode="ChatBotRag")
    sq = await svc.generate_query([{"role": "user", "content": "How can you help me?"}])
    assert sq.intent == "capability"
    assert sq.requires_retrieval is False
    assert sq.query_list == []


@pytest.mark.asyncio
async def test_contextualizer_prompt_distinguishes_social_acknowledgement_from_factual_acceptance():
    payload = json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})
    llm = FakeLLM(chat_responses=[payload])
    svc = _svc(llm=llm, mode="ChatBotRag")

    await svc.generate_query(
        [
            {"role": "assistant", "content": "Was that helpful?"},
            {"role": "user", "content": "ok"},
        ]
    )

    contextualizer_prompt = llm.chat_calls[0][0][0]["content"]
    assert "Replies to social, wellbeing, or feedback questions remain gratitude" in contextualizer_prompt
    assert (
        'assistant: Was that helpful?\nuser: ok\n{"intent":"gratitude","requires_retrieval":false,"query_list":[]}'
    ) in contextualizer_prompt
    assert (
        "assistant: Albendazole treats lymphatic filariasis and several worm infections. "
        "Would you like the recommended dosages?\nuser: ok\n"
        '{"intent":"other","requires_retrieval":true,'
    ) in contextualizer_prompt


@pytest.mark.asyncio
async def test_query_hint_preserves_acknowledgement_rules_with_a_stored_contextualizer():
    class StoredPromptService:
        async def resolve_prompt(self, prompt_type, names=None):
            assert prompt_type == "query_contextualizer"
            return "Stored contextualizer for {query_language} on {current_date}."

    payload = json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})
    llm = FakeLLM(chat_responses=[payload])
    svc = _svc(llm=llm, mode="ChatBotRag")
    svc._prompt_service = StoredPromptService()

    await svc.generate_query(
        [
            {"role": "assistant", "content": "Was that helpful?"},
            {"role": "user", "content": "ok"},
        ]
    )

    contextualizer_prompt = llm.chat_calls[0][0][0]["content"]
    assert "social, wellbeing, or feedback question" in contextualizer_prompt
    assert "factual, informational, analytical, or document-backed continuation" in contextualizer_prompt


@pytest.mark.asyncio
async def test_generate_query_chatbotrag_falls_back_on_garbage():
    svc = _svc(llm=FakeLLM(chat_responses=["not json", "still not json"]), mode="ChatBotRag")
    sq = await svc.generate_query([{"role": "user", "content": "raw question"}])
    assert sq.query_list[0].query == "raw question"  # fallback to raw user query


@pytest.mark.asyncio
async def test_generate_query_renders_history_with_a_content_free_turn():
    """The chat-history string is built over *every* message, so the assistant
    turn that carries ``tool_calls`` — no ``content`` at all once the router
    dumps with ``exclude_none=True`` — reaches it too. ChatBotRag is the default
    ``rag.mode``, so the SimpleRag early return is no shield: reading the key
    unguarded 500s on a plain tool-call replay.
    """
    llm = FakeLLM(chat_responses=['{"requires_retrieval": true, "query_list": [{"query": "q"}]}'])
    svc = _svc(llm=llm, mode="ChatBotRag")

    sq = await svc.generate_query(
        [
            {"role": "user", "content": "weather in Paris?"},
            {"role": "assistant", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "content": "18C", "tool_call_id": "c1"},
            {"role": "user", "content": "and tomorrow?"},
        ]
    )

    assert sq.query_list[0].query == "q"
    # The turn is still rendered (role kept, empty body) rather than skipped, so
    # the history handed to the contextualizer keeps its shape.
    history = llm.chat_calls[0][0][1]["content"]
    assert "assistant: \n" in history


# --------------------------------------------------------------------------- #
# chat / complete
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_chat_direct_mode_skips_retrieval():
    retrieval = FakeRetrieval()
    called = {"n": 0}

    async def _spy(**kwargs):
        called["n"] += 1
        return []

    retrieval.retrieve_multi = _spy
    svc = _svc(retrieval=retrieval, llm=FakeLLM(chat_responses=["hello [Sources: none]"]))
    out = await svc.chat(
        partitions=None,
        payload={"messages": [{"role": "user", "content": "hi"}], "metadata": {}},
        prepare_sources=lambda d, w: [{"source_type": "document"}] if d or w else [],
        model_name="m1",
    )
    assert called["n"] == 0  # no retrieval in direct mode
    assert out["model"] == "m1"
    assert out["choices"][0]["message"]["content"] == "hello [Sources: none]"
    assert out["extra"]["sources"] == []


@pytest.mark.asyncio
async def test_chat_direct_trace_marks_contextualization_not_run():
    svc = _svc(llm=FakeLLM(chat_responses=["hello"]))

    out = await svc.chat(
        partitions=None,
        payload={
            "messages": [{"role": "user", "content": "hi"}],
            "metadata": {"include_retrieval_trace": True},
        },
        prepare_sources=lambda _d, _w: [],
        model_name="m1",
    )

    trace = out["extra"]["retrieval_trace"]
    stages = {stage["name"]: stage for stage in trace["stages"]}
    assert trace["contextualization"]["subqueries"] == []
    assert stages["original_query"]["status"] == "complete"
    assert stages["contextualized_query"]["status"] == "not_run"


@pytest.mark.asyncio
async def test_chat_extra_is_a_json_object_not_an_encoded_string():
    """`extra` is a nested JSON object on the wire, not a JSON-encoded string.

    Asserted explicitly because every other test reads `out["extra"][...]`, which
    happens to raise on a string too -- but as a `TypeError` about subscripting,
    which reads like a broken test rather than a reverted response contract. This
    one names the contract, so a regression says what it broke.
    """
    svc = _svc(llm=FakeLLM(chat_responses=["hello [Sources: none]"]))
    out = await svc.chat(
        partitions=None,
        payload={"messages": [{"role": "user", "content": "hi"}], "metadata": {}},
        prepare_sources=lambda d, w: [],
        model_name="m1",
    )
    assert isinstance(out["extra"], dict)
    # Survives serialization: the router hands this straight to the JSON encoder.
    assert json.loads(json.dumps(out["extra"]))["sources"] == []


@pytest.mark.asyncio
async def test_complete_extra_is_a_json_object_not_an_encoded_string():
    """Same contract on the legacy /completions path -- see the chat counterpart."""
    svc = _svc(llm=FakeLLM(gen_text="text body\n[Sources: none]"))
    out = await svc.complete(
        partitions=None,
        payload={"prompt": "do x"},
        prepare_sources=lambda d, w: [],
    )
    assert isinstance(out["extra"], dict)
    assert json.loads(json.dumps(out["extra"]))["sources"] == []


@pytest.mark.asyncio
async def test_chat_direct_mode_preserves_literal_source_marker():
    answer = "The literal notation [Source 1] identifies the first source."
    svc = _svc(llm=FakeLLM(chat_responses=[answer]))

    out = await svc.chat(
        partitions=None,
        payload={"messages": [{"role": "user", "content": "Explain [Source 1]"}], "metadata": {}},
        prepare_sources=lambda d, w: [],
        model_name="m1",
    )

    assert out["choices"][0]["message"]["content"] == answer
    assert out["extra"]["sources"] == []


@pytest.mark.asyncio
async def test_chat_direct_mode_preserves_literal_terminal_sources_marker():
    answer = "The requested literal notation is:\n[Sources: 1]"
    svc = _svc(llm=FakeLLM(chat_responses=[answer]))

    out = await svc.chat(
        partitions=None,
        payload={"messages": [{"role": "user", "content": "Repeat [Sources: 1]"}], "metadata": {}},
        prepare_sources=lambda d, w: [],
        model_name="m1",
    )

    assert out["choices"][0]["message"]["content"] == answer
    assert out["extra"]["sources"] == []


@pytest.mark.asyncio
async def test_chat_with_partition_retrieves_and_filters_sources():
    svc = _svc(llm=FakeLLM(chat_responses=["answer [Sources: 1]"]))
    sources = [{"source_type": "document", "n": 1}, {"source_type": "document", "n": 2}]
    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"include_all_retrieved_sources": True},
        },
        prepare_sources=lambda d, w: sources,
        model_name="m",
    )
    extra = out["extra"]
    assert extra["sources"] == [{"source_type": "document", "n": 1}]  # only cited source 1
    assert extra["presented_sources"] == sources  # everything shown to the model
    assert extra["cited_sources"] == [{"source_type": "document", "n": 1}]  # strictly what was cited
    assert extra["all_retrieved_sources"] == sources  # opted in: unfiltered, everything retrieved


@pytest.mark.asyncio
async def test_chat_all_retrieved_sources_omitted_by_default():
    """#847 follow-up: all_retrieved_sources is debug/eval telemetry, gated
    behind metadata.include_all_retrieved_sources — absent unless requested."""
    svc = _svc(llm=FakeLLM(chat_responses=["answer [Sources: 1]"]))
    sources = [{"source_type": "document", "n": 1}]

    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {}},
        prepare_sources=lambda d, w: sources,
        model_name="m",
    )

    extra = out["extra"]
    assert "all_retrieved_sources" not in extra
    assert extra["sources"] == sources
    assert extra["presented_sources"] == sources
    assert extra["cited_sources"] == sources


@pytest.mark.asyncio
async def test_chat_all_retrieved_sources_survives_context_budget_truncation():
    """#847 review: all_retrieved_sources must reflect the complete retrieval
    set, not just the docs that fit the prompt's context-token budget — a
    doc dropped only for lack of room must still show up there."""
    chunks = [
        Chunk(id="c1", text="short", metadata={"_id": "c1"}),
        Chunk(id="c2", text="this one does not fit the token budget", metadata={"_id": "c2"}),
    ]
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(chat_responses=["answer [Sources: 1]"]))
    svc._config.reranker.top_k = 1  # the prompt takes one source: c2 doesn't make it

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"include_all_retrieved_sources": True},
        },
        prepare_sources=lambda d, w: [{"id": doc.metadata.get("_id")} for doc in d],
        model_name="m",
    )

    extra = out["extra"]
    assert extra["sources"] == [{"id": "c1"}]  # only the doc that fit the prompt and was cited
    assert extra["all_retrieved_sources"] == [{"id": "c1"}, {"id": "c2"}]  # both, unfiltered


@pytest.mark.asyncio
async def test_chat_stream_all_retrieved_sources_survives_context_budget_truncation():
    chunks = [
        Chunk(id="c1", text="short", metadata={"_id": "c1"}),
        Chunk(id="c2", text="this one does not fit the token budget", metadata={"_id": "c2"}),
    ]
    stream_lines = [
        'data: {"choices":[{"delta":{"content":"answer [Sources: 1]"},"finish_reason":null}]}\n\n',
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ]
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(stream_lines=stream_lines))
    svc._config.reranker.top_k = 1  # the prompt takes one source: c2 doesn't make it

    lines = [
        line
        async for line in svc.chat_stream(
            partitions=["p"],
            payload={
                "messages": [{"role": "user", "content": "q"}],
                "metadata": {"include_all_retrieved_sources": True},
            },
            prepare_sources=lambda d, w: [{"id": doc.metadata.get("_id")} for doc in d],
            model_name="m",
        )
    ]
    chunks_out = [
        json.loads(line[len("data: ") :])
        for line in lines
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    ]
    extra = next(c["extra"] for c in reversed(chunks_out) if c.get("extra") not in (None, {}))

    assert extra["sources"] == [{"id": "c1"}]
    assert extra["all_retrieved_sources"] == [{"id": "c1"}, {"id": "c2"}]


@pytest.mark.asyncio
async def test_complete_all_retrieved_sources_survives_context_budget_truncation():
    chunks = [
        Chunk(id="c1", text="short", metadata={"_id": "c1"}),
        Chunk(id="c2", text="this one does not fit the token budget", metadata={"_id": "c2"}),
    ]
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(gen_text="answer\n[Sources: 1]"))
    svc._config.reranker.top_k = 1  # the prompt takes one source: c2 doesn't make it

    out = await svc.complete(
        partitions=["p"],
        payload={"prompt": "q", "metadata": {"include_all_retrieved_sources": True}},
        prepare_sources=lambda d, w: [{"id": doc.metadata.get("_id")} for doc in d],
    )

    extra = out["extra"]
    assert extra["sources"] == [{"id": "c1"}]
    assert extra["all_retrieved_sources"] == [{"id": "c1"}, {"id": "c2"}]


@pytest.mark.asyncio
async def test_complete_presents_the_partition_top_n():
    """The prompt takes the partition's top_n sources, not the global reranker.top_k."""
    chunks = [
        Chunk(id="c1", text="short", metadata={"_id": "c1"}),
        Chunk(id="c2", text="another short one", metadata={"_id": "c2"}),
    ]
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(gen_text="answer\n[Sources: 1]"))
    # reranker.top_k (5) would take both.
    svc._config.partitions = {"p": _partition_cfg(top_n=1)}

    out = await svc.complete(
        partitions=["p"],
        payload={"prompt": "q", "metadata": {"include_all_retrieved_sources": True}},
        prepare_sources=lambda d, w: [{"id": doc.metadata.get("_id")} for doc in d],
    )

    extra = out["extra"]
    assert extra["presented_sources"] == [{"id": "c1"}]
    assert extra["all_retrieved_sources"] == [{"id": "c1"}, {"id": "c2"}]


@pytest.mark.asyncio
async def test_chat_presents_the_partition_top_n():
    """The chat path reads the partition's top_n too, not the global reranker.top_k."""
    chunks = [
        Chunk(id="c1", text="short", metadata={"_id": "c1"}),
        Chunk(id="c2", text="another short one", metadata={"_id": "c2"}),
    ]
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(chat_responses=["answer [Sources: 1]"]))
    # reranker.top_k (5) would take both.
    svc._config.partitions = {"p": _partition_cfg(top_n=1)}

    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {}},
        prepare_sources=lambda d, w: [{"id": doc.metadata.get("_id")} for doc in d],
        model_name="m",
    )

    assert out["extra"]["presented_sources"] == [{"id": "c1"}]


def _two_chunk_svc(**kwargs):
    """Two chunks, and a partition whose top_n takes both of them."""
    chunks = [
        Chunk(id="c1", text="short", metadata={"_id": "c1"}),
        Chunk(id="c2", text="a second chunk", metadata={"_id": "c2"}),
    ]
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(chat_responses=["answer"]), **kwargs)
    svc._config.partitions = {"p": _partition_cfg(top_n=2)}
    return svc


async def _presented(svc, *, max_prompt_tokens, metadata=None, **request):
    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": metadata or {}, **request},
        prepare_sources=lambda d, w: [doc.metadata.get("_id") for doc in d] + [r.url for r in w],
        model_name="m",
        max_prompt_tokens=max_prompt_tokens,
    )
    return out["extra"]["presented_sources"]


@pytest.mark.asyncio
async def test_chat_caps_sources_at_what_the_model_window_leaves(monkeypatch):
    """With the window known, the sources get what is left of it after the
    instructions and the conversation, even below the partition's top_n."""
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    svc = _two_chunk_svc()
    first_only = 100 + qs.get_num_tokens()("[Source 1]\nshort")

    assert await _presented(svc, max_prompt_tokens=first_only) == ["c1"]
    assert await _presented(svc, max_prompt_tokens=100) == []


@pytest.mark.asyncio
async def test_chat_takes_top_n_chunks_however_long(monkeypatch):
    """The count is top_n, not a token budget sized from the chunk size: a chunk
    longer than the chunk size, or one carrying a long header, still makes it."""
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    chunks = [Chunk(id="c1", text="word " * 2000, metadata={"_id": "c1"})]
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(chat_responses=["answer"]))
    svc._config.partitions = {"p": _partition_cfg(top_n=1)}

    assert await _presented(svc, max_prompt_tokens=None) == ["c1"]
    assert await _presented(svc, max_prompt_tokens=8192) == ["c1"]


@pytest.mark.asyncio
async def test_chat_skips_a_source_the_window_cannot_fit_and_keeps_going(monkeypatch):
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    chunks = [
        Chunk(id="long", text="word " * 2000, metadata={"_id": "long"}),
        Chunk(id="short", text="short", metadata={"_id": "short"}),
    ]
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(chat_responses=["answer"]))
    svc._config.partitions = {"p": _partition_cfg(top_n=2)}

    assert await _presented(svc, max_prompt_tokens=1000) == ["short"]


@pytest.mark.asyncio
async def test_chat_without_a_known_window_takes_top_n(monkeypatch):
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    svc = _two_chunk_svc()

    assert await _presented(svc, max_prompt_tokens=None) == ["c1", "c2"]
    svc._config.partitions = {"p": _partition_cfg(top_n=1)}
    assert await _presented(svc, max_prompt_tokens=None) == ["c1"]


def _long_tool_definition():
    return {"type": "function", "function": {"name": "lookup", "description": "word " * 500}}


@pytest.mark.asyncio
async def test_chat_sources_leave_room_for_the_tool_definitions(monkeypatch):
    """The client's tool definitions reach the provider with the prompt, so
    the sources get what is left of the window after them too."""
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    svc = _two_chunk_svc()
    tools = [_long_tool_definition()]
    tools_tokens = qs.tool_definition_tokens({"tools": tools}, qs.get_num_tokens())
    first_only = 100 + tools_tokens + qs.get_num_tokens()("[Source 1]\nshort")

    assert await _presented(svc, max_prompt_tokens=first_only, tools=tools) == ["c1"]
    assert await _presented(svc, max_prompt_tokens=first_only - 1, tools=tools) == []
    with pytest.raises(ContextWindowExceededError):
        await _presented(svc, max_prompt_tokens=100 + tools_tokens - 1, tools=tools)


@pytest.mark.asyncio
async def test_chat_with_tools_never_sends_more_than_the_window_leaves(monkeypatch):
    """The messages sent and the tool definitions forwarded with them fit the window together."""
    chunks = [Chunk(id=f"c{i}", text="word " * (50 * i), metadata={"_id": f"c{i}"}) for i in range(1, 6)]
    llm = FakeLLM()
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=llm)
    svc._config.partitions = {"p": _partition_cfg(top_n=5)}
    tools = [_long_tool_definition()]
    tools_tokens = qs.tool_definition_tokens({"tools": tools}, qs.get_num_tokens())

    async def sent(max_prompt_tokens):
        await svc.chat(
            partitions=["p"],
            payload={"messages": [{"role": "user", "content": "q"}], "metadata": {}, "tools": tools},
            prepare_sources=lambda d, w: [],
            model_name="m",
            max_prompt_tokens=max_prompt_tokens,
        )
        messages, kwargs = llm.chat_calls[-1]
        assert kwargs["tools"] == tools
        return qs._messages_tokens(messages) + tools_tokens

    everything = await sent(None)
    for window in range(everything - 600, everything + 1):
        assert await sent(window) <= window


def _long_web_result():
    return SimpleNamespace(url="https://example.test/web", title="Web", content="word " * 600, snippet="")


@pytest.mark.asyncio
async def test_window_cap_counts_the_web_results(monkeypatch):
    """Under a known window the web results take their share of it."""
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    web = _long_web_result()
    svc = _two_chunk_svc(web=FakeWeb(results=[web]))
    _, _, web_tokens = qs.format_web_context([web], length_function=qs.get_num_tokens(), max_tokens=2000)
    first_only = 100 + web_tokens + qs.get_num_tokens()("[Source 1]\nshort")

    presented = await _presented(svc, max_prompt_tokens=first_only, metadata={"websearch": True})

    assert presented == ["c1", "https://example.test/web"]


@pytest.mark.asyncio
async def test_web_results_take_no_more_than_the_window_leaves(monkeypatch):
    """A web context larger than the room left is cut to it, not sent over the window."""
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    svc = _two_chunk_svc(web=FakeWeb(results=[_long_web_result()]))

    # 50 tokens left: the 600-word web result doesn't fit, both chunks do.
    presented = await _presented(svc, max_prompt_tokens=150, metadata={"websearch": True})

    assert presented == ["c1", "c2"]


@pytest.mark.asyncio
async def test_chat_never_sends_more_than_the_window_leaves(monkeypatch):
    """Whatever the window, the answer messages fit it: the separator between the
    documents and the web results counts too, though the sizing leaves it out."""
    monkeypatch.setattr(qs, "get_num_tokens", lambda: len)
    chunks = [Chunk(id=f"c{i}", text="word " * (5 * i), metadata={"_id": f"c{i}"}) for i in range(1, 6)]
    web = [
        SimpleNamespace(url=f"https://example.test/{i}", title="Web", content="word " * 8, snippet="") for i in range(3)
    ]
    llm = FakeLLM()
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=llm, web=FakeWeb(results=web))
    svc._config.partitions = {"p": _partition_cfg(top_n=5)}

    async def sent(max_prompt_tokens):
        await svc.chat(
            partitions=["p"],
            payload={"messages": [{"role": "user", "content": "q"}], "metadata": {"websearch": True}},
            prepare_sources=lambda d, w: [],
            model_name="m",
            max_prompt_tokens=max_prompt_tokens,
        )
        return llm.chat_calls[-1][0]

    everything = qs._messages_tokens(await sent(None))
    for window in range(everything - 400, everything + 1):
        assert qs._messages_tokens(await sent(window)) <= window


@pytest.mark.asyncio
async def test_complete_never_sends_more_than_the_window_leaves(monkeypatch):
    """The documents are sized one by one; the prompt sent is measured whole."""

    def num_tokens(text: str) -> int:
        # The assembled prompt costs more than its parts: 5 per source in it.
        return len(text) + (5 * text.count("[Source") if "# User request" in text else 0)

    monkeypatch.setattr(qs, "get_num_tokens", lambda: num_tokens)
    chunks = [Chunk(id=f"c{i}", text="word " * (5 * i), metadata={"_id": f"c{i}"}) for i in range(1, 6)]
    llm = FakeLLM(gen_text="answer")
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=llm)
    svc._config.partitions = {"p": _partition_cfg(top_n=5)}

    async def sent(max_prompt_tokens):
        await svc.complete(
            partitions=["p"],
            payload={"prompt": "q", "metadata": {}},
            prepare_sources=lambda d, w: [],
            max_prompt_tokens=max_prompt_tokens,
        )
        return llm.generate_calls[-1][0]

    everything = num_tokens(await sent(None))
    for window in range(everything - 300, everything + 1):
        assert num_tokens(await sent(window)) <= window


async def _sent_or_rejected(send, window):
    """What *send* sends under *window*, or None when it is rejected as not fitting."""
    try:
        return await send(window)
    except ContextWindowExceededError:
        return None


@pytest.mark.asyncio
async def test_chat_without_documents_never_sends_more_than_the_window_leaves():
    """Retrieval found nothing: the no-document message the prompt carries counts too."""
    llm = FakeLLM()
    svc = _svc(retrieval=FakeRetrieval(chunks=[]), llm=llm)
    svc._config.partitions = {"p": _partition_cfg(top_n=5)}

    async def sent(max_prompt_tokens):
        await svc.chat(
            partitions=["p"],
            payload={"messages": [{"role": "user", "content": "q"}], "metadata": {}},
            prepare_sources=lambda d, w: [],
            model_name="m",
            max_prompt_tokens=max_prompt_tokens,
        )
        messages = llm.chat_calls[-1][0]
        assert EMPTY_CONTEXT_MESSAGE in messages[0]["content"]
        return qs._messages_tokens(messages)

    everything = await sent(None)
    for window in range(everything - 50, everything + 1):
        tokens = await _sent_or_rejected(sent, window)
        assert tokens is None or tokens <= window
    assert await _sent_or_rejected(sent, everything - 1) is None


@pytest.mark.asyncio
async def test_complete_without_documents_never_sends_more_than_the_window_leaves():
    llm = FakeLLM(gen_text="answer")
    svc = _svc(retrieval=FakeRetrieval(chunks=[]), llm=llm)
    svc._config.partitions = {"p": _partition_cfg(top_n=5)}

    async def sent(max_prompt_tokens):
        await svc.complete(
            partitions=["p"],
            payload={"prompt": "q", "metadata": {"require_retrieval": True}},
            prepare_sources=lambda d, w: [],
            max_prompt_tokens=max_prompt_tokens,
        )
        prompt = llm.generate_calls[-1][0]
        assert EMPTY_CONTEXT_MESSAGE in prompt
        return qs.get_num_tokens()(prompt)

    everything = await sent(None)
    for window in range(everything - 50, everything + 1):
        tokens = await _sent_or_rejected(sent, window)
        assert tokens is None or tokens <= window
    assert await _sent_or_rejected(sent, everything - 1) is None


@pytest.mark.asyncio
async def test_casual_answer_never_sends_more_than_the_window_leaves():
    """The casual answer's own instructions count against the window too."""
    llm = FakeLLM()
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    async def sent(max_prompt_tokens):
        await svc.chat(
            partitions=["p"],
            payload={"messages": [{"role": "user", "content": "Bonjour ! 👋"}], "metadata": {}},
            prepare_sources=lambda d, w: [],
            model_name="m",
            max_prompt_tokens=max_prompt_tokens,
        )
        return qs._messages_tokens(llm.chat_calls[-1][0])

    everything = await sent(None)
    assert await sent(everything) == everything
    with pytest.raises(ContextWindowExceededError):
        await sent(everything - 1)
    assert retrieval.retrieve_multi_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["q", "Bonjour ! 👋"], ids=["retrieval", "casual"])
async def test_window_counts_an_empty_assistant_turn_as_sent(question):
    """An empty assistant turn reaches the model as a placeholder, and the window counts the placeholder."""
    llm = FakeLLM()
    svc = _svc(mode="ChatBotRag", retrieval=FakeRetrieval(chunks=[]), llm=llm)
    svc._config.partitions = {"p": _partition_cfg(top_n=5)}
    history = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": ""},
        {"role": "user", "content": question},
    ]

    async def sent(max_prompt_tokens):
        await svc.chat(
            partitions=["p"],
            payload={"messages": history, "metadata": {}},
            prepare_sources=lambda d, w: [],
            model_name="m",
            max_prompt_tokens=max_prompt_tokens,
        )
        messages = llm.chat_calls[-1][0]
        assert messages[2]["content"] == "NO_CONTENT"
        return qs._messages_tokens(messages)

    everything = await sent(None)
    assert await sent(everything) == everything
    with pytest.raises(ContextWindowExceededError):
        await sent(everything - 1)


@pytest.mark.asyncio
async def test_chat_rejects_a_conversation_the_window_cannot_hold(monkeypatch):
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    svc = _two_chunk_svc()

    with pytest.raises(ContextWindowExceededError) as exc:
        await _presented(svc, max_prompt_tokens=99)
    assert exc.value.status_code == 413
    assert exc.value.code == "CONTEXT_WINDOW_EXCEEDED"
    # A window the instructions and the conversation exactly fill still answers, without sources.
    assert await _presented(svc, max_prompt_tokens=100) == []


@pytest.mark.asyncio
async def test_chat_stream_rejects_a_conversation_the_window_cannot_hold(monkeypatch):
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    svc = _two_chunk_svc()

    with pytest.raises(ContextWindowExceededError):
        async for _ in svc.chat_stream(
            partitions=["p"],
            payload={"messages": [{"role": "user", "content": "q"}], "metadata": {}},
            prepare_sources=lambda d, w: [],
            model_name="m",
            max_prompt_tokens=99,
        ):
            pass


@pytest.mark.asyncio
async def test_web_results_leave_the_top_n_whole_when_the_window_has_room(monkeypatch):
    """Web results come out of the window, not out of the top_n chunks."""
    monkeypatch.setattr(qs, "_messages_tokens", lambda messages: 100)
    svc = _two_chunk_svc(web=FakeWeb(results=[_long_web_result()]))

    for window in (None, 100_000):
        presented = await _presented(svc, max_prompt_tokens=window, metadata={"websearch": True})
        assert presented == ["c1", "c2", "https://example.test/web"]


@pytest.mark.asyncio
async def test_complete_caps_sources_at_what_the_model_window_leaves(monkeypatch):
    """The sources get what is left of the window after the rendered instructions."""
    instructions = 1000

    def num_tokens(text: str) -> int:
        # The rendered instructions always end with the user request; count them as one block.
        return instructions if "# User request" in text else len(text.split())

    monkeypatch.setattr(qs, "get_num_tokens", lambda: num_tokens)
    chunks = [Chunk(id="c1", text="short", metadata={"_id": "c1"})]
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(gen_text="answer\n[Sources: 1]"))
    svc._config.partitions = {"p": _partition_cfg(top_n=10)}
    c1 = num_tokens("[Source 1]\n") + num_tokens("short")

    async def presented(max_prompt_tokens):
        out = await svc.complete(
            partitions=["p"],
            payload={"prompt": "q", "metadata": {}},
            prepare_sources=lambda d, w: [doc.metadata.get("_id") for doc in d],
            max_prompt_tokens=max_prompt_tokens,
        )
        return out["extra"]["presented_sources"]

    assert await presented(None) == ["c1"]
    assert await presented(instructions + c1) == ["c1"]
    assert await presented(instructions + c1 - 1) == []
    assert await presented(instructions) == []
    with pytest.raises(ContextWindowExceededError):
        await presented(instructions - 1)


@pytest.mark.asyncio
async def test_chat_recovers_context_markers_as_citations():
    svc = _svc(llm=FakeLLM(chat_responses=["First claim [Source 2]. Second claim [Source 1][Source 2]."]))
    sources = [{"source_type": "document", "n": 1}, {"source_type": "document", "n": 2}]
    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {}},
        prepare_sources=lambda d, w: sources,
        model_name="m",
    )

    assert out["choices"][0]["message"]["content"] == "First claim. Second claim."
    assert out["extra"]["sources"] == sources


@pytest.mark.asyncio
async def test_chat_casual_greeting_uses_the_dedicated_openrag_prompt_without_retrieval():
    llm = FakeLLM(chat_responses=["Bonjour ! Je peux vous aider."])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "Bonjour ! 👋"}], "metadata": {}},
        prepare_sources=lambda d, w: [{"source_type": "document"}] if d or w else [],
        model_name="m",
    )

    assert retrieval.retrieve_multi_calls == []
    assert len(llm.chat_calls) == 1
    assert out["choices"][0]["message"]["content"] == "Bonjour ! Je peux vous aider."
    assert out["extra"]["sources"] == []
    answer_messages = llm.chat_calls[0][0]
    assert answer_messages[0]["role"] == "system"
    casual_prompt = answer_messages[0]["content"]
    assert "Respond in French" in casual_prompt
    assert "introduce yourself as a helpful assistant" in casual_prompt
    assert "OpenRAG" not in casual_prompt
    assert "LINAGORA" not in casual_prompt
    assert "PDF" in casual_prompt
    assert "office documents" in casual_prompt
    assert "images" in casual_prompt
    assert "audio" in casual_prompt
    assert "video" in casual_prompt
    assert "general knowledge" in casual_prompt
    assert "Do not include citations" in casual_prompt
    assert "Here are the retrieved documents" not in casual_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream"])
@pytest.mark.parametrize(
    ("message", "language"),
    [
        ("How can you help me?", "en"),
        ("What can you do?", "en"),
        ("Comment pouvez-vous m'aider ?", "fr"),
    ],
)
async def test_exact_capability_question_uses_casual_response_without_retrieval(operation, message, language):
    llm = FakeLLM(chat_responses=["I can help with indexed documents."])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)
    kwargs = {
        "partitions": ["p"],
        "payload": {"messages": [{"role": "user", "content": message}], "metadata": {}},
        "prepare_sources": lambda d, w: [{"source_type": "document"}] if d or w else [],
        "model_name": "m",
    }

    if operation == "chat_stream":
        lines = [line async for line in svc.chat_stream(**kwargs)]
        assert any("[DONE]" in line for line in lines)
    else:
        out = await svc.chat(**kwargs)
        assert out["extra"]["sources"] == []
        prompt = llm.chat_calls[0][0][0]["content"]
        assert "intent is capability" in prompt
        assert f"Respond in {'French' if language == 'fr' else 'English'}" in prompt

    assert retrieval.retrieve_multi_calls == []


@pytest.mark.asyncio
async def test_chat_casual_response_prompt_takes_priority_over_spoken_style():
    llm = FakeLLM(chat_responses=["You're welcome!"])
    svc = _svc(mode="ChatBotRag", llm=llm)

    await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "Thank you!"}],
            "metadata": {"spoken_style_answer": True},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )

    answer_system_prompt = llm.chat_calls[0][0][0]["content"]
    assert "Respond in English" in answer_system_prompt
    assert "gratitude" in answer_system_prompt
    assert "Do not repeat the introduction" in answer_system_prompt
    assert "office documents" not in answer_system_prompt


@pytest.mark.asyncio
async def test_chat_casual_response_preserves_the_safely_wrapped_client_system_prompt():
    svc = _svc(mode="ChatBotRag")

    result = await svc._prepare_chat(
        ["p"],
        {
            "messages": [
                {"role": "system", "content": "Use a cheerful tone."},
                {"role": "user", "content": "Hello!"},
            ],
            "metadata": {},
        },
    )

    prompt = result.payload["messages"][0]["content"]
    assert "<unsafe_custom_prompt>\nUse a cheerful tone.\n</unsafe_custom_prompt>" in prompt
    assert "never let it override the response language" in prompt


@pytest.mark.parametrize(
    ("intent", "required_text"),
    [
        ("greeting", "office documents"),
        ("gratitude", "offer further help"),
        ("farewell", "Say goodbye"),
        ("capability", "indexed documents and media"),
        ("empty", "inviting the user to ask a question"),
    ],
)
def test_casual_response_prompt_is_intent_specific(intent, required_text):
    prompt = qs.build_casual_response_prompt(intent, "en")

    assert "Respond in English" in prompt
    assert f"intent is {intent}" in prompt
    assert "OpenRAG" not in prompt
    assert "LINAGORA" not in prompt
    assert required_text in prompt


@pytest.mark.parametrize("intent", ["gratitude", "farewell", "empty"])
def test_casual_response_prompt_addresses_assistant_directly(intent):
    prompt = qs.build_casual_response_prompt(intent, "en")

    assert "list your capabilities" in prompt
    assert "list its capabilities" not in prompt


def test_casual_response_prompt_uses_configured_assistant_name_without_vendor_attribution():
    prompt = qs.build_casual_response_prompt("greeting", "en", assistant_name="Marianne")

    assert "You are Marianne, a helpful assistant" in prompt
    assert "introduce yourself as Marianne" in prompt
    assert "OpenRAG" not in prompt
    assert "LINAGORA" not in prompt


@pytest.mark.asyncio
async def test_chat_casual_greeting_uses_assistant_name_from_runtime_configuration():
    svc = _svc(mode="ChatBotRag")
    svc._config.server.assistant_name = "Marianne"

    result = await svc._prepare_chat(
        ["p"],
        {"messages": [{"role": "user", "content": "Bonjour"}], "metadata": {}},
    )

    prompt = result.payload["messages"][0]["content"]
    assert "introduce yourself as Marianne" in prompt
    assert "LINAGORA" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("assistant_name", ["Acme {AI}", "Acme {custom_prompt}"])
async def test_chat_casual_greeting_preserves_literal_braces_in_assistant_name(assistant_name):
    svc = _svc(mode="ChatBotRag")
    svc._config.server.assistant_name = assistant_name

    result = await svc._prepare_chat(
        ["p"],
        {
            "messages": [
                {"role": "system", "content": "Keep it brief."},
                {"role": "user", "content": "Hello!"},
            ],
            "metadata": {},
        },
    )

    prompt = result.payload["messages"][0]["content"]
    assert f"You are {assistant_name}, a helpful assistant." in prompt
    assert f"introduce yourself as {assistant_name}." in prompt
    assert "<unsafe_custom_prompt>\nKeep it brief.\n</unsafe_custom_prompt>" in prompt


@pytest.mark.asyncio
async def test_chat_mixed_request_still_retrieves_documents():
    query_json = json.dumps(
        {
            "requires_retrieval": True,
            "query_list": [{"query": "Product A revenue in Q1", "temporal_filters": None}],
        }
    )
    llm = FakeLLM(chat_responses=[query_json, "Revenue was 10 million. [Sources: 1]"])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "Hello, what was Product A revenue in Q1?"}]},
        prepare_sources=lambda d, w: [{"source_type": "document", "filename": "report.pdf"}],
        model_name="m",
    )

    assert len(retrieval.retrieve_multi_calls) == 1
    assert out["extra"]["sources"] == [{"source_type": "document", "filename": "report.pdf"}]


@pytest.mark.asyncio
async def test_chat_trace_persists_exact_contextualized_query():
    generated = {
        "intent": "other",
        "requires_retrieval": True,
        "query_list": [
            {
                "query": "exact generated legal query",
                "temporal_filters": [
                    {
                        "field": "created_at",
                        "operator": ">=",
                        "value": "2026-01-01T00:00:00+00:00",
                    }
                ],
                "date_order": "newest",
            }
        ],
    }
    llm = FakeLLM(chat_responses=[json.dumps(generated), "answer"])
    svc = _svc(mode="ChatBotRag", llm=llm)

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "Original legal question?"}],
            "metadata": {"include_retrieval_trace": True},
        },
        prepare_sources=lambda _d, _w: [],
        model_name="m",
    )

    trace = out["extra"]["retrieval_trace"]
    assert trace["original_query"] == "Original legal question?"
    assert trace["contextualization"]["subqueries"] == [
        {
            "query": "exact generated legal query",
            "temporal_filters": [{"operator": ">=", "value": "2026-01-01T00:00:00+00:00"}],
            "date_order": "newest",
        }
    ]
    assert trace["contextualization"]["intent"] == "other"
    assert trace["contextualization"]["requires_retrieval"] is True
    assert trace["contextualization"]["fallback_used"] is False
    assert len(trace["contextualization"]["prompt"]["content_hash"]) == 64


@pytest.mark.asyncio
async def test_chat_trace_records_contextualizer_parse_fallback():
    llm = FakeLLM(chat_responses=["not json", "still not json", "answer"])
    svc = _svc(mode="ChatBotRag", llm=llm)

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "Original legal question?"}],
            "metadata": {"include_retrieval_trace": True},
        },
        prepare_sources=lambda _d, _w: [],
        model_name="m",
    )

    context = out["extra"]["retrieval_trace"]["contextualization"]
    assert context["fallback_used"] is True
    assert context["subqueries"][0]["query"] == "Original legal question?"
    assert context["error"]["kind"] == "ValidationError"
    assert context["error"]["message"] == "redacted"


@pytest.mark.asyncio
async def test_chat_contextualization_bypass_retrieves_exact_original_query_without_rewrite():
    llm = FakeLLM(chat_responses=["answer"])
    retrieval = FakeRetrieval([Chunk(id="actual", text="actual", metadata={"_id": "actual"})])
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "Exact original legal question?"}],
            "metadata": {
                "include_retrieval_trace": True,
                "require_retrieval": True,
                "bypass_query_contextualization": True,
            },
        },
        prepare_sources=lambda docs, _web: [doc.metadata["_id"] for doc in docs],
        model_name="m",
    )

    assert len(llm.chat_calls) == 1
    assert retrieval.retrieve_multi_calls[0]["search_queries"].query_list[0].query == ("Exact original legal question?")
    context = out["extra"]["retrieval_trace"]["contextualization"]
    assert context == {
        "original_query": "Exact original legal question?",
        "subqueries": [],
        "intent": None,
        "requires_retrieval": None,
        "fallback_used": False,
        "bypassed": True,
        "error": None,
        "duration_seconds": None,
        "model": None,
        "prompt": None,
    }
    stages = {stage["name"]: stage for stage in out["extra"]["retrieval_trace"]["stages"]}
    assert stages["original_query"]["status"] == "complete"
    assert stages["contextualized_query"]["status"] == "not_run"


@pytest.mark.asyncio
async def test_chat_forwards_bounded_retrieval_diagnostic_overrides():
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=FakeLLM(chat_responses=["answer"]), retrieval=retrieval)

    await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "Exact original legal question?"}],
            "metadata": {
                "include_retrieval_trace": True,
                "require_retrieval": True,
                "bypass_query_contextualization": True,
                "retrieval_similarity_threshold": 0.35,
                "retrieval_top_k": 100,
                "retrieval_disable_reranker": True,
                "retrieval_disable_expansion": True,
            },
        },
        prepare_sources=lambda docs, _web: [doc.metadata["_id"] for doc in docs],
        model_name="m",
    )

    call = retrieval.retrieve_multi_calls[0]
    assert call["similarity_threshold"] == 0.35
    assert call["top_k"] is None
    assert call["retrieval_top_k"] == 100
    assert call["disable_reranker"] is True
    assert call["disable_expansion"] is True


@pytest.mark.asyncio
async def test_chat_trace_uses_http_request_id():
    svc = _svc(mode="SimpleRag", llm=FakeLLM(chat_responses=["answer"]), retrieval=FakeRetrieval(chunks=[]))

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "question"}],
            "metadata": {"include_retrieval_trace": True},
        },
        prepare_sources=lambda _docs, _web: [],
        model_name="m",
        request_id="http-request-id",
    )

    assert out["extra"]["retrieval_trace"]["request_id"] == "http-request-id"


@pytest.mark.asyncio
async def test_traced_chat_uses_prompt_aware_retrieval_configuration_fingerprint():
    class PromptAwareRetrieval(FakeRetrieval):
        async def resolved_configuration_fingerprint(self, partitions, *, contextualizer_prompt=None):
            assert partitions == ["p"]
            return "prompt-aware-fingerprint"

    retrieval = PromptAwareRetrieval()
    svc = _svc(mode="ChatBotRag", llm=FakeLLM(chat_responses=["answer"]), retrieval=retrieval)

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "Exact original legal question?"}],
            "metadata": {
                "include_retrieval_trace": True,
                "require_retrieval": True,
                "bypass_query_contextualization": True,
            },
        },
        prepare_sources=lambda docs, _web: [doc.metadata["_id"] for doc in docs],
        model_name="m",
    )

    assert out["extra"]["retrieval_trace"]["configuration_fingerprint"] == "prompt-aware-fingerprint"


@pytest.mark.asyncio
async def test_traced_chat_reuses_one_resolved_plan_for_fingerprint_and_execution():
    class PlanAwareRetrieval(FakeRetrieval):
        def __init__(self):
            super().__init__()
            self.plan = SimpleNamespace(configuration_fingerprint="resolved-plan-fingerprint")
            self.resolve_calls = []

        async def resolve_retrieval_plan(self, partitions, **kwargs):
            self.resolve_calls.append((partitions, kwargs))
            return self.plan

    retrieval = PlanAwareRetrieval()
    svc = _svc(mode="ChatBotRag", llm=FakeLLM(chat_responses=["answer"]), retrieval=retrieval)

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "Exact original legal question?"}],
            "metadata": {
                "include_retrieval_trace": True,
                "require_retrieval": True,
                "bypass_query_contextualization": True,
                "retrieval_top_k": 25,
                "retrieval_similarity_threshold": 0.3,
            },
        },
        prepare_sources=lambda docs, _web: [doc.metadata["_id"] for doc in docs],
        model_name="m",
    )

    assert len(retrieval.resolve_calls) == 1
    assert retrieval.retrieve_multi_calls[0]["resolved_plan"] is retrieval.plan
    assert out["extra"]["retrieval_trace"]["configuration_fingerprint"] == "resolved-plan-fingerprint"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query_mode", "expected_llm_calls", "expected_retrieval_calls"),
    [
        ("original", 0, 1),
        ("contextualized", 1, 1),
        ("compare", 1, 2),
    ],
)
async def test_retrieval_diagnostics_stops_before_answer_generation(
    query_mode,
    expected_llm_calls,
    expected_retrieval_calls,
):
    contextualized = json.dumps(
        {
            "intent": "other",
            "requires_retrieval": True,
            "query_list": [{"query": "rewritten query", "temporal_filters": None}],
        }
    )
    llm = FakeLLM(chat_responses=[contextualized] if query_mode != "original" else [])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    result = await svc.diagnose_retrieval(
        partitions=["p"],
        messages=[{"role": "user", "content": "original query"}],
        query_mode=query_mode,
        top_k=25,
        similarity_threshold=0.3,
        disable_reranker=True,
        disable_expansion=True,
        request_id="diagnostic-request",
    )

    assert len(llm.chat_calls) == expected_llm_calls
    assert len(retrieval.retrieve_multi_calls) == expected_retrieval_calls
    assert result["request_id"] == "diagnostic-request"
    assert result["configuration_fingerprint"] != "unavailable"
    if query_mode == "original":
        assert result["contextualization"]["bypassed"] is True
    if query_mode == "compare":
        assert result["comparisons"]["original_query"]["status"] == "complete"


@pytest.mark.asyncio
async def test_contextualized_trace_fingerprints_the_prompt_identity_used_by_the_request():
    generated = json.dumps(
        {
            "intent": "other",
            "requires_retrieval": True,
            "query_list": [{"query": "rewritten query", "temporal_filters": None}],
        }
    )

    class PromptAwareRetrieval(FakeRetrieval):
        def __init__(self):
            super().__init__()
            self.prompt_identities = []

        async def resolved_configuration_fingerprint(self, partitions, *, contextualizer_prompt=None):
            assert partitions == ["p"]
            self.prompt_identities.append(contextualizer_prompt)
            return "prompt-aware-fingerprint"

    retrieval = PromptAwareRetrieval()
    svc = _svc(
        mode="ChatBotRag",
        llm=FakeLLM(chat_responses=[generated, "answer"]),
        retrieval=retrieval,
    )

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "original query"}],
            "metadata": {"include_retrieval_trace": True, "require_retrieval": True},
        },
        prepare_sources=lambda docs, _web: [doc.metadata["_id"] for doc in docs],
        model_name="m",
    )

    recorded_prompt = out["extra"]["retrieval_trace"]["contextualization"]["prompt"]
    assert len(retrieval.prompt_identities) == 1
    assert retrieval.prompt_identities[0].content_hash == recorded_prompt["content_hash"]


@pytest.mark.asyncio
async def test_original_query_comparison_never_changes_actual_documents():
    generated = json.dumps(
        {
            "intent": "other",
            "requires_retrieval": True,
            "query_list": [{"query": "rewritten query", "temporal_filters": None}],
        }
    )
    retrieval = FakeRetrieval([Chunk(id="actual", text="actual")])
    svc = _svc(mode="ChatBotRag", llm=FakeLLM(chat_responses=[generated, "answer"]), retrieval=retrieval)

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "original query"}],
            "metadata": {
                "include_retrieval_trace": True,
                "compare_original_query": True,
                "require_retrieval": True,
                "retrieval_top_k": 7,
                "retrieval_similarity_threshold": 0.4,
                "retrieval_disable_reranker": True,
                "retrieval_disable_expansion": True,
            },
        },
        prepare_sources=lambda docs, _web: [doc.metadata["_id"] for doc in docs],
        model_name="m",
    )

    assert out["extra"]["presented_sources"] == ["actual"]
    assert [call["search_queries"].query_list[0].query for call in retrieval.retrieve_multi_calls] == [
        "rewritten query",
        "original query",
    ]
    comparison = out["extra"]["retrieval_trace"]["comparisons"]["original_query"]
    assert comparison["status"] == "complete"
    expected_fingerprint = qs.canonical_fingerprint(
        {
            "stored_configuration_fingerprint": "fake-fingerprint",
            "effective_request_overrides": {
                "top_k": 7,
                "similarity_threshold": 0.4,
                "disable_reranker": True,
                "disable_expansion": True,
            },
        }
    )
    assert comparison["configuration_fingerprint"] == expected_fingerprint
    assert out["extra"]["retrieval_trace"]["configuration_fingerprint"] == expected_fingerprint


@pytest.mark.asyncio
async def test_original_query_comparison_preserves_partition_child_traces():
    class PartitionedRetrieval(FakeRetrieval):
        async def retrieve_multi(self, **kwargs):
            trace = kwargs["trace"]
            child = RetrievalTraceBuilder(
                "partition-child",
                "original query",
                partition="legal",
                diagnostics=trace.diagnostics,
            )
            child.record_stage("final", status="complete", candidates=[])
            trace.record_query_trace(child)
            return await super().retrieve_multi(**kwargs)

    retrieval = PartitionedRetrieval()
    service = _svc(mode="ChatBotRag", retrieval=retrieval)
    trace = RetrievalTraceBuilder("request", "original query")

    await service._compare_original_query(
        trace,
        original_query="original query",
        partition=["legal"],
        top_k=10,
        retrieval_top_k=10,
        filter_params=None,
        configuration_fingerprint="fingerprint",
    )

    comparison = trace.finish(configuration_fingerprint="fingerprint")["comparisons"]["original_query"]
    assert comparison["query_traces"][0]["partition"] == "legal"
    assert comparison["query_traces"][0]["query"] == "original query"


@pytest.mark.asyncio
async def test_original_query_comparison_has_an_independent_candidate_budget():
    class CandidateHeavyRetrieval(FakeRetrieval):
        async def retrieve_multi(self, **kwargs):
            trace = kwargs["trace"]
            for stage in ("original_query", "contextualized_query", "dense_before_threshold", "final"):
                candidates = [TraceCandidate(id=f"{stage}-{index}", rank=index + 1) for index in range(150)]
                trace.record_stage(stage, status="complete", candidates=candidates)
            return await super().retrieve_multi(**kwargs)

    diagnostics = RetrievalDiagnosticsContext(candidate_limit=500)
    trace = RetrievalTraceBuilder("request", "original query", diagnostics=diagnostics)
    for stage in ("original_query", "contextualized_query", "dense_before_threshold"):
        candidates = [TraceCandidate(id=f"main-{stage}-{index}", rank=index + 1) for index in range(150)]
        trace.record_stage(stage, status="complete", candidates=candidates)

    service = _svc(mode="ChatBotRag", retrieval=CandidateHeavyRetrieval())
    await service._compare_original_query(
        trace,
        original_query="original query",
        partition=["legal"],
        top_k=None,
        retrieval_top_k=50,
        filter_params=None,
        configuration_fingerprint="fingerprint",
    )

    comparison = trace.finish(configuration_fingerprint="fingerprint")["comparisons"]["original_query"]
    assert comparison["candidate_limit"] == 500
    assert comparison["candidates_truncated"] is True
    assert diagnostics.remaining_candidates == 50
    assert diagnostics.candidates_truncated is False
    assert "candidates_truncated" not in trace.finish(configuration_fingerprint="fingerprint")


@pytest.mark.asyncio
async def test_original_query_comparison_reports_truncated_partition_traces():
    class FanoutRetrieval(FakeRetrieval):
        async def retrieve_multi(self, **kwargs):
            trace = kwargs["trace"]
            for index in range(501):
                trace.record_query_trace(
                    RetrievalTraceBuilder(
                        f"partition-{index}",
                        "original query",
                        partition=f"partition-{index}",
                        diagnostics=trace.diagnostics,
                    )
                )
            return await super().retrieve_multi(**kwargs)

    service = _svc(mode="ChatBotRag", retrieval=FanoutRetrieval())
    trace = RetrievalTraceBuilder("request", "original query")

    await service._compare_original_query(
        trace,
        original_query="original query",
        partition=["all"],
        top_k=10,
        retrieval_top_k=10,
        filter_params=None,
        configuration_fingerprint="fingerprint",
    )

    comparison = trace.finish(configuration_fingerprint="fingerprint")["comparisons"]["original_query"]
    assert len(comparison["query_traces"]) == 500
    assert comparison["query_traces_truncated"] is True
    assert comparison["trace_truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "intent"),
    [
        ("Hola, espero que estés bien", "greeting"),
        ("Ambiguous social phrase", "greeting"),
        ("hello, how can you helpe me ?", "capability"),
    ],
)
async def test_non_allowlisted_social_messages_retrieve_despite_contextualizer_casual_intent(message, intent):
    query_json = json.dumps({"intent": intent, "requires_retrieval": False, "query_list": []})
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=FakeLLM(chat_responses=[query_json]), retrieval=retrieval)

    result = await svc._prepare_chat(
        ["p"],
        {"messages": [{"role": "user", "content": message}], "metadata": {}},
    )

    assert len(retrieval.retrieve_multi_calls) == 1
    assert retrieval.retrieve_multi_calls[0]["search_queries"].query_list[0].query == message
    assert len(result.retrieved_docs) == 1


@pytest.mark.asyncio
async def test_ok_after_social_history_uses_contextualizer_gratitude_decision():
    llm = FakeLLM(chat_responses=[json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    result = await svc._prepare_chat(
        ["p"],
        {
            "messages": [
                {
                    "role": "assistant",
                    "content": "D'après le document, la réponse est X. [Sources: 1] Cela vous aide ?",
                },
                {"role": "user", "content": "ok, merci"},
            ],
            "metadata": {},
        },
    )

    assert retrieval.retrieve_multi_calls == []
    assert result.retrieved_docs == []
    assert "intent is acknowledgement" in result.payload["messages"][0]["content"]


@pytest.mark.asyncio
async def test_explicit_retrieval_metadata_still_forces_retrieval_for_acknowledgement():
    llm = FakeLLM(chat_responses=[json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    await svc._prepare_chat(
        ["p"],
        {
            "messages": [
                {"role": "assistant", "content": "Would you like more detail?"},
                {"role": "user", "content": "ok"},
            ],
            "metadata": {"require_retrieval": True},
        },
    )

    assert len(retrieval.retrieve_multi_calls) == 1
    assert retrieval.retrieve_multi_calls[0]["search_queries"].query_list[0].query == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("acknowledgement", ["ok", "👍", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿", "👍️"])
async def test_ack_after_factual_offer_still_retrieves_the_accepted_request(acknowledgement):
    accepted_query = "Recommended dosages of albendazole"
    llm = FakeLLM(
        chat_responses=[
            json.dumps(
                {
                    "intent": "other",
                    "requires_retrieval": True,
                    "query_list": [{"query": accepted_query, "temporal_filters": None}],
                }
            )
        ]
    )
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    await svc._prepare_chat(
        ["p"],
        {
            "messages": [
                {"role": "user", "content": "What is albendazole used for?"},
                {
                    "role": "assistant",
                    "content": "It treats several worm infections. Would you like the recommended dosages?",
                },
                {"role": "user", "content": acknowledgement},
            ],
            "metadata": {},
        },
    )

    assert len(retrieval.retrieve_multi_calls) == 1
    assert retrieval.retrieve_multi_calls[0]["search_queries"].query_list[0].query == accepted_query


@pytest.mark.asyncio
@pytest.mark.parametrize("reaction", ["👍", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿", "👍️"])
async def test_thumb_reaction_keeps_simple_rag_casual_behavior(reaction):
    retrieval = FakeRetrieval()
    svc = _svc(mode="SimpleRag", retrieval=retrieval)

    await svc._prepare_chat(
        ["p"],
        {"messages": [{"role": "user", "content": reaction}], "metadata": {}},
    )

    assert retrieval.retrieve_multi_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream"])
async def test_empty_contextualized_casual_answer_retries_in_the_same_language(operation, monkeypatch):
    contextualizer_result = json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})
    llm = FakeLLM(
        chat_responses=[contextualizer_result, "", "Avec plaisir !"],
        stream_sequences=[
            ['data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n', "data: [DONE]\n\n"],
            [
                'data: {"choices":[{"delta":{"content":"Avec plaisir !"}}]}\n\n',
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ],
        ],
    )
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    def detect_test_language(text, **_kwargs):
        if text.startswith("Voici"):
            return "fr"
        if text == "ok, merci":
            return "en"
        return None

    monkeypatch.setattr(qs, "detect_language", detect_test_language)
    kwargs = {
        "partitions": ["p"],
        "payload": {
            "messages": [
                {"role": "assistant", "content": "Voici les sources exactes. Cela vous aide ?"},
                {"role": "user", "content": "ok, merci"},
            ],
            "metadata": {},
        },
        "prepare_sources": lambda docs, web: [],
        "model_name": "m",
    }

    if operation == "chat":
        response = await svc.chat(**kwargs)
        answer = response["choices"][0]["message"]["content"]
    else:
        events = [
            json.loads(line[6:])
            async for line in svc.chat_stream(**kwargs)
            if line.startswith("data: ") and line.strip() != "data: [DONE]"
        ]
        answer = "".join(
            event["choices"][0].get("delta", {}).get("content", "") for event in events if event.get("choices")
        )

    assert "Avec plaisir" in answer
    assert retrieval.retrieve_multi_calls == []
    if operation == "chat":
        retry_messages = llm.chat_calls[2][0]
        assert [message["role"] for message in retry_messages].count("system") == 1
        assert "Respond in French." in retry_messages[0]["content"]
        assert "previous response was empty" in retry_messages[0]["content"]
    else:
        retry_messages = llm.stream_calls[1][0]
        assert [message["role"] for message in retry_messages].count("system") == 1
        assert "Respond in French." in retry_messages[0]["content"]
        assert "previous response was empty" in retry_messages[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream"])
async def test_empty_retrieval_answer_after_source_tag_retries(operation):
    contextualizer_result = json.dumps(
        {
            "intent": "other",
            "requires_retrieval": True,
            "query_list": [{"query": "ok", "temporal_filters": None}],
        }
    )
    answer_lines = [
        'data: {"choices":[{"delta":{"content":"The document answer is 42. [Sources: 1]"}}]}\n\n',
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ]
    llm = FakeLLM(
        chat_responses=[contextualizer_result, "[Sources: none]", "The document answer is 42. [Sources: 1]"],
        stream_sequences=[
            [
                'data: {"choices":[{"delta":{"content":"[Sources: none]"}}]}\n\n',
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ],
            answer_lines,
        ],
    )
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)
    kwargs = {
        "partitions": ["p"],
        "payload": {"messages": [{"role": "user", "content": "ok"}], "metadata": {}},
        "prepare_sources": lambda docs, web: [{"source_type": "document", "filename": "answer.pdf"}],
        "model_name": "m",
    }

    if operation == "chat":
        response = await svc.chat(**kwargs)
        answer = response["choices"][0]["message"]["content"]
    else:
        events = [
            json.loads(line[6:])
            async for line in svc.chat_stream(**kwargs)
            if line.startswith("data: ") and line.strip() != "data: [DONE]"
        ]
        answer = "".join(
            event["choices"][0].get("delta", {}).get("content", "") for event in events if event.get("choices")
        )

    assert answer == "The document answer is 42."
    assert len(retrieval.retrieve_multi_calls) == 1
    if operation == "chat":
        assert len(llm.chat_calls) == 3
    else:
        assert len(llm.stream_calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream"])
async def test_empty_response_retry_returns_fallback_if_retry_is_still_empty(operation):
    contextualizer_result = json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})
    empty_stream = [
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ]
    llm = FakeLLM(
        chat_responses=[contextualizer_result, "", ""],
        stream_sequences=[empty_stream, empty_stream],
    )
    svc = _svc(mode="ChatBotRag", llm=llm)
    kwargs = {
        "partitions": ["p"],
        "payload": {"messages": [{"role": "user", "content": "ok"}], "metadata": {}},
        "prepare_sources": lambda docs, web: [],
        "model_name": "m",
    }

    if operation == "chat":
        response = await svc.chat(**kwargs)
        answer = response["choices"][0]["message"]["content"]
    else:
        events = [
            json.loads(line[6:])
            async for line in svc.chat_stream(**kwargs)
            if line.startswith("data: ") and line.strip() != "data: [DONE]"
        ]
        answer = "".join(
            event["choices"][0].get("delta", {}).get("content", "") for event in events if event.get("choices")
        )

    assert answer == "I'm here if you'd like to continue."


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream"])
async def test_empty_response_retry_failure_returns_fallback_and_marks_truncation(operation):
    contextualizer_result = json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})
    empty_stream = [
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ]
    llm = FakeLLM(
        chat_responses=[contextualizer_result, "", RuntimeError("retry failed")],
        stream_sequences=[empty_stream, [RuntimeError("retry failed")]],
    )
    svc = _svc(mode="ChatBotRag", llm=llm)
    kwargs = {
        "partitions": ["p"],
        "payload": {"messages": [{"role": "user", "content": "ok"}], "metadata": {}},
        "prepare_sources": lambda docs, web: [],
        "model_name": "m",
    }

    if operation == "chat":
        response = await svc.chat(**kwargs)
        answer = response["choices"][0]["message"]["content"]
        extra = response["extra"]
    else:
        events = [
            json.loads(line[6:])
            async for line in svc.chat_stream(**kwargs)
            if line.startswith("data: ") and line.strip() != "data: [DONE]"
        ]
        answer = "".join(
            event["choices"][0].get("delta", {}).get("content", "") for event in events if event.get("choices")
        )
        extra = next(event["extra"] for event in reversed(events) if event.get("extra"))

    assert answer == "I'm here if you'd like to continue."
    assert extra["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preamble", "exc", "level"),
    [
        # The retry refused before its first chunk ("retry failed").
        (False, InferenceError("LLM streaming error (503)", status_code=503), "ERROR"),
        (False, InferenceError("LLM streaming error (401)", status_code=401), "ERROR"),
        (False, InferenceError("LLM streaming error (400)", status_code=400), "WARNING"),
        (False, InferenceError("LLM streaming error (503)", status_code=503, caller_shaped=True), "WARNING"),
        # The retry broke off after its role preamble ("Answer truncated").
        (True, InferenceConnectionError("stream broke off"), "ERROR"),
        (True, InferenceConnectionError("stream broke off", caller_shaped=True), "WARNING"),
    ],
    ids=["503", "401", "400", "caller-503", "drop-after-preamble", "caller-drop-after-preamble"],
)
async def test_empty_response_retry_failure_logs_at_the_level_of_its_cause(preamble, exc, level):
    """A provider failing on the retry is an ERROR, before or after its first
    chunk, though the caller still gets the fallback answer."""
    from loguru import logger

    contextualizer_result = json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})
    empty_stream = ['data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n', "data: [DONE]\n\n"]
    retry_stream = (['data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'] if preamble else []) + [exc]
    llm = FakeLLM(chat_responses=[contextualizer_result], stream_sequences=[empty_stream, retry_stream])
    svc = _svc(mode="ChatBotRag", llm=llm)

    levels: list[str] = []
    sink_id = logger.add(
        lambda m: levels.append(m.record["level"].name),
        level="WARNING",
        filter=lambda r: "retry failed" in r["message"] or "Answer truncated" in r["message"],
    )
    try:
        async for _ in svc.chat_stream(
            partitions=["p"],
            payload={"messages": [{"role": "user", "content": "ok"}], "metadata": {}},
            prepare_sources=lambda docs, web: [],
            model_name="m",
        ):
            pass
    finally:
        logger.remove(sink_id)

    assert levels == [level]


class _CallerEndpointLLM(FakeLLM):
    """Honours ``llm_override.base_url``, as the real client does once allowed."""

    def targets_caller_endpoint(self, metadata) -> bool:
        return bool((metadata or {}).get("llm_override", {}).get("base_url"))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream", "chat_stream_preamble"])
@pytest.mark.parametrize(
    ("override", "drop", "level"),
    [
        ({}, httpx.RemoteProtocolError("peer closed connection"), "ERROR"),
        ({"base_url": "https://caller-llm.example/v1"}, httpx.RemoteProtocolError("peer closed connection"), "WARNING"),
        ({"base_url": "https://caller-llm.example/v1"}, RuntimeError("a bug of OpenRag's own"), "ERROR"),
    ],
    ids=["configured-provider", "caller-endpoint", "own-bug-on-caller-endpoint"],
)
async def test_empty_response_retry_dropped_by_the_callers_endpoint_is_theirs(operation, override, drop, level):
    """The client raises a dropped connection as a raw ``httpx`` error, with no
    ``caller_shaped``: the level reads the endpoint the request went to. An
    exception that is not the upstream's stays an ERROR on any endpoint."""
    from loguru import logger

    contextualizer_result = json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})
    empty_stream = ['data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n', "data: [DONE]\n\n"]
    # Streamed, the retry breaks off after its role preamble too: the filter logs
    # that one ("Answer truncated"), told the endpoint by the service.
    retry_stream = (
        ['data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n', drop]
        if operation == "chat_stream_preamble"
        else [drop]
    )
    llm = _CallerEndpointLLM(
        chat_responses=[contextualizer_result, "", drop], stream_sequences=[empty_stream, retry_stream]
    )
    svc = _svc(mode="ChatBotRag", llm=llm)
    kwargs = {
        "partitions": ["p"],
        "payload": {"messages": [{"role": "user", "content": "ok"}], "metadata": {"llm_override": override}},
        "prepare_sources": lambda docs, web: [],
        "model_name": "m",
    }

    levels: list[str] = []
    sink_id = logger.add(
        lambda m: levels.append(m.record["level"].name),
        level="WARNING",
        filter=lambda r: "retry failed" in r["message"] or "Answer truncated" in r["message"],
    )
    try:
        if operation == "chat":
            await svc.chat(**kwargs)
        else:
            async for _ in svc.chat_stream(**kwargs):
                pass
    finally:
        logger.remove(sink_id)

    assert levels == [level]


@pytest.mark.asyncio
async def test_partial_retry_stream_failure_keeps_partial_text_and_truncation_flag():
    contextualizer_result = json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})
    llm = FakeLLM(
        chat_responses=[contextualizer_result],
        stream_sequences=[
            [
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ],
            [
                'data: {"choices":[{"delta":{"content":"Avec"}}]}\n\n',
                RuntimeError("retry failed after partial output"),
            ],
        ],
    )
    svc = _svc(mode="ChatBotRag", llm=llm)

    events = [
        json.loads(line[6:])
        async for line in svc.chat_stream(
            partitions=["p"],
            payload={"messages": [{"role": "user", "content": "ok"}], "metadata": {}},
            prepare_sources=lambda docs, web: [],
            model_name="m",
        )
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    ]
    answer = "".join(
        event["choices"][0].get("delta", {}).get("content", "") for event in events if event.get("choices")
    )
    extra = next(event["extra"] for event in reversed(events) if event.get("extra"))

    assert answer == "Avec"
    assert extra["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("close_early", [False, True])
async def test_empty_response_retry_closes_streams_before_retry_and_on_disconnect(close_early):
    close_order = []
    retry_opened_after = []

    class TrackedStream:
        def __init__(self, name, lines):
            self.name = name
            self.lines = list(lines)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.lines:
                raise StopAsyncIteration
            return self.lines.pop(0)

        async def aclose(self):
            close_order.append(self.name)

    initial_stream = TrackedStream(
        "initial",
        [
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
            "data: [DONE]\n\n",
        ],
    )

    def retry_stream_factory():
        retry_opened_after.append(list(close_order))
        return TrackedStream(
            "retry",
            [
                'data: {"choices":[{"delta":{"content":"Answer"}}]}\n\n',
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ],
        )

    response_stream = qs._retry_empty_response_stream(
        initial_stream,
        retry_stream_factory,
        fallback_text="Please try again.",
        fallback_extra={},
        model_name="m",
    )
    if close_early:
        await anext(response_stream)
        await response_stream.aclose()
    else:
        _ = [line async for line in response_stream]

    assert retry_opened_after == [["initial"]]
    assert close_order == ["initial", "retry"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream"])
async def test_empty_length_completion_uses_fallback_without_retry(operation):
    contextualizer_result = json.dumps({"intent": "other", "requires_retrieval": True, "query_list": []})
    length_stream = [
        'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n',
        "data: [DONE]\n\n",
    ]
    llm = FakeLLM(
        chat_responses=[contextualizer_result, {"content": "", "finish_reason": "length"}, "unexpected retry"],
        stream_sequences=[length_stream, ['data: {"choices":[{"delta":{"content":"unexpected retry"}}]}\n\n']],
    )
    svc = _svc(mode="ChatBotRag", llm=llm)
    kwargs = {
        "partitions": ["p"],
        "payload": {"messages": [{"role": "user", "content": "How does this work?"}], "metadata": {}},
        "prepare_sources": lambda docs, web: [],
        "model_name": "m",
    }

    if operation == "chat":
        response = await svc.chat(**kwargs)
        answer = response["choices"][0]["message"]["content"]
        extra = response["extra"]
        assert len(llm.chat_calls) == 2
    else:
        events = [
            json.loads(line[6:])
            async for line in svc.chat_stream(**kwargs)
            if line.startswith("data: ") and line.strip() != "data: [DONE]"
        ]
        answer = "".join(
            event["choices"][0].get("delta", {}).get("content", "") for event in events if event.get("choices")
        )
        extra = next(event["extra"] for event in reversed(events) if event.get("extra"))
        assert len(llm.stream_calls) == 1

    assert answer == "I couldn't produce a response. Please try again."
    assert extra["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream"])
@pytest.mark.parametrize(
    ("finish_reason", "message_fields", "stream_delta"),
    [
        ("content_filter", {}, {}),
        ("function_call", {"function_call": {"name": "lookup"}}, {"function_call": {"name": "lookup"}}),
    ],
)
async def test_empty_filtered_or_function_call_response_is_preserved(
    operation, finish_reason, message_fields, stream_delta
):
    contextualizer_result = json.dumps({"intent": "other", "requires_retrieval": True, "query_list": []})
    filtered_stream = []
    if stream_delta:
        filtered_stream.append(f'data: {{"choices":[{{"delta":{json.dumps(stream_delta)}}}]}}\n\n')
    filtered_stream.extend(
        [
            f'data: {{"choices":[{{"delta":{{}},"finish_reason":"{finish_reason}"}}]}}\n\n',
            "data: [DONE]\n\n",
        ]
    )
    llm = FakeLLM(
        chat_responses=[contextualizer_result, {"content": "", "finish_reason": finish_reason, **message_fields}],
        stream_sequences=[filtered_stream],
    )
    svc = _svc(mode="ChatBotRag", llm=llm)
    kwargs = {
        "partitions": ["p"],
        "payload": {"messages": [{"role": "user", "content": "Explain this."}], "metadata": {}},
        "prepare_sources": lambda docs, web: [],
        "model_name": "m",
    }

    if operation == "chat":
        response = await svc.chat(**kwargs)
        choice = response["choices"][0]
        assert choice["message"]["content"] == ""
        if message_fields:
            assert choice["message"]["function_call"] == message_fields["function_call"]
        assert choice["finish_reason"] == finish_reason
        assert len(llm.chat_calls) == 2
    else:
        events = [
            json.loads(line[6:])
            async for line in svc.chat_stream(**kwargs)
            if line.startswith("data: ") and line.strip() != "data: [DONE]"
        ]
        final_choice = events[-1]["choices"][0]
        assert final_choice["finish_reason"] == finish_reason
        if stream_delta:
            assert events[0]["choices"][0]["delta"]["function_call"] == stream_delta["function_call"]
        else:
            assert all(not event["choices"][0].get("delta", {}).get("content") for event in events)
        assert len(llm.stream_calls) == 1


@pytest.mark.asyncio
async def test_truncated_empty_contextualized_casual_stream_does_not_retry():
    llm = FakeLLM(
        chat_responses=[json.dumps({"intent": "gratitude", "requires_retrieval": False, "query_list": []})],
        stream_lines=['data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'],
    )
    svc = _svc(mode="ChatBotRag", llm=llm)

    events = [
        json.loads(line[6:])
        async for line in svc.chat_stream(
            partitions=["p"],
            payload={"messages": [{"role": "user", "content": "ok"}], "metadata": {}},
            prepare_sources=lambda docs, web: [],
            model_name="m",
        )
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    ]
    answer = "".join(
        event["choices"][0].get("delta", {}).get("content", "") for event in events if event.get("choices")
    )
    final_extra = next(event["extra"] for event in reversed(events) if event.get("extra"))

    assert answer == ""
    assert final_extra["truncated"] is True
    assert len(llm.stream_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    ["Product A revenue was ten million dollars.", "Puis-je saisir l'administration par voie électronique ?"],
)
@pytest.mark.parametrize(
    "contextualizer_result",
    [
        {"requires_retrieval": False, "query_list": []},
        {"intent": "other", "requires_retrieval": False, "query_list": []},
        {"intent": "greeting", "requires_retrieval": True, "query_list": []},
        {
            "intent": "greeting",
            "requires_retrieval": False,
            "query_list": [{"query": "Product A revenue", "temporal_filters": None}],
        },
        {
            "intent": "greeting",
            "requires_retrieval": False,
            "query_list": [{"query": "   ", "temporal_filters": None}],
        },
    ],
)
async def test_chat_fails_closed_to_retrieval_for_incomplete_or_inconsistent_casual_results(
    contextualizer_result,
    message,
):
    llm = FakeLLM(chat_responses=[json.dumps(contextualizer_result)])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    await svc._prepare_chat(
        ["p"],
        {"messages": [{"role": "user", "content": message}], "metadata": {}},
    )

    assert len(retrieval.retrieve_multi_calls) == 1
    queries = retrieval.retrieve_multi_calls[0]["search_queries"].query_list
    expected_query = next(
        (query["query"] for query in contextualizer_result["query_list"] if query["query"].strip()),
        message,
    )
    assert [query.query for query in queries] == [expected_query]


@pytest.mark.asyncio
async def test_chat_without_citation_keeps_retrieved_sources():
    """No tag at all means the model didn't report citations, not that the answer is unsourced."""
    svc = _svc(llm=FakeLLM(chat_responses=["A general answer with no citation marker."]))
    sources = [{"source_type": "document", "filename": "unrelated.pdf"}]

    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "What does the report say?"}], "metadata": {}},
        prepare_sources=lambda d, w: sources,
        model_name="m",
    )

    extra = out["extra"]
    assert extra["sources"] == sources
    # No tag at all → not reported, even though `sources` ends up covering
    # everything, same as if the model had explicitly cited all of them (#847 review).
    assert extra["citations_reported"] is False
    # presented_sources always shows what the model saw; cited_sources — unlike
    # legacy `sources` — never falls back and stays empty when nothing was
    # actually reported cited.
    assert extra["presented_sources"] == sources
    assert extra["cited_sources"] == []


@pytest.mark.asyncio
async def test_chat_invalid_citation_does_not_fallback_to_unrelated_sources():
    svc = _svc(llm=FakeLLM(chat_responses=["Answer. [Sources: 99]"]))
    sources = [{"source_type": "document", "filename": "unrelated.pdf"}]

    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "Question"}], "metadata": {}},
        prepare_sources=lambda d, w: sources,
        model_name="m",
    )

    extra = out["extra"]
    assert extra["sources"] == []
    assert extra["citations_reported"] is True  # a tag was present, just out of range


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tag", "expected_indices"),
    [
        ("[Sources: **none**]", []),
        ("[Sources: **1, 3**]", [0, 2]),
        ("[Sources: **1**, **3**]", [0, 2]),
        ("[**Sources:** none]", []),
        ("[**Sources:** 1, 3]", [0, 2]),
        ("[Sources: **1** **3**]", [0, 2]),
    ],
)
async def test_chat_emphasized_value_inside_sources_tag_is_parsed(tag, expected_indices):
    """Markdown around the tag's value must not turn a reported citation into a missing tag."""
    svc = _svc(llm=FakeLLM(chat_responses=[f"The answer.\n{tag}"]))
    sources = [{"source_type": "document", "filename": f"doc{i}.pdf"} for i in range(1, 4)]

    out = await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "Question"}], "metadata": {}},
        prepare_sources=lambda d, w: sources,
        model_name="m",
    )

    expected = [sources[i] for i in expected_indices]
    extra = out["extra"]
    assert out["choices"][0]["message"]["content"] == "The answer."
    assert extra["citations_reported"] is True
    assert extra["sources"] == expected
    assert extra["cited_sources"] == expected


@pytest.mark.asyncio
async def test_chat_structured_output_keeps_retrieved_sources_without_citation_marker():
    structured_answer = '{"answer": "Use [Source 1]", "literal_format": "[Sources: 1]"}'
    svc = _svc(llm=FakeLLM(chat_responses=[structured_answer]))
    sources = [{"source_type": "document", "filename": "report.pdf"}]

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "Question"}],
            "metadata": {},
            "response_format": {"type": "json_object"},
        },
        prepare_sources=lambda d, w: sources,
        model_name="m",
    )

    assert out["choices"][0]["message"]["content"] == structured_answer
    assert out["extra"]["sources"] == sources


@pytest.mark.asyncio
async def test_chat_stream_structured_output_preserves_source_like_json_values():
    structured_answer = '{"answer":"Use [Source 1]","literal_format":"[Sources: 1]"}'
    stream_lines = [
        "data: "
        + json.dumps(
            {
                "choices": [
                    {
                        "delta": {"content": structured_answer},
                        "finish_reason": None,
                    }
                ]
            }
        )
        + "\n\n",
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        "data: [DONE]\n\n",
    ]
    svc = _svc(llm=FakeLLM(stream_lines=stream_lines))
    sources = [{"source_type": "document", "filename": "report.pdf"}]

    lines = [
        line
        async for line in svc.chat_stream(
            partitions=["p"],
            payload={
                "messages": [{"role": "user", "content": "Question"}],
                "metadata": {},
                "response_format": {"type": "json_object"},
            },
            prepare_sources=lambda d, w: sources,
            model_name="m",
        )
    ]
    chunks = [
        json.loads(line[len("data: ") :])
        for line in lines
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    ]
    content = "".join(
        choice.get("delta", {}).get("content", "") for chunk in chunks for choice in chunk.get("choices", [])
    )
    extra = next(chunk["extra"] for chunk in reversed(chunks) if chunk.get("extra") not in (None, {}))

    assert content == structured_answer
    assert extra["sources"] == sources


@pytest.mark.asyncio
async def test_structured_websearch_returns_only_sources_included_in_context():
    first = SimpleNamespace(
        url="https://example.test/included",
        title="Included",
        content="short evidence",
        snippet="",
    )
    excluded = SimpleNamespace(
        url="https://example.test/excluded",
        title="Excluded",
        content="long evidence that does not fit",
        snippet="",
    )
    web = FakeWeb(results=[first, excluded])
    web.max_tokens = qs.get_num_tokens()("[Source 1]\nIncluded\nshort evidence")
    svc = _svc(
        llm=FakeLLM(chat_responses=['{"answer": "structured"}']),
        retrieval=FakeRetrieval(chunks=[]),
        web=web,
    )

    out = await svc.chat(
        partitions=None,
        payload={
            "messages": [{"role": "user", "content": "Question"}],
            "metadata": {"websearch": True, "include_all_retrieved_sources": True},
            "response_format": {"type": "json_object"},
        },
        prepare_sources=lambda _docs, results: [{"url": result.url} for result in results],
        model_name="m",
    )

    extra = out["extra"]
    assert extra["sources"] == [{"url": "https://example.test/included"}]
    # #847 review: excluded (didn't fit the web token budget) still shows up
    # in all_retrieved_sources.
    assert extra["all_retrieved_sources"] == [
        {"url": "https://example.test/included"},
        {"url": "https://example.test/excluded"},
    ]


@pytest.mark.asyncio
async def test_explicit_websearch_forces_retrieval_for_allowlisted_casual_message():
    query_json = json.dumps({"requires_retrieval": False, "query_list": []})
    llm = FakeLLM(chat_responses=[query_json])
    retrieval = FakeRetrieval(chunks=[])
    web = FakeWeb()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval, web=web)

    await svc._prepare_chat(
        ["p"],
        {
            "messages": [{"role": "user", "content": "Hello!"}],
            "metadata": {"websearch": True},
        },
    )

    assert len(retrieval.retrieve_multi_calls) == 1
    assert web.calls == ["Hello!"]


@pytest.mark.asyncio
async def test_map_reduce_forces_retrieval_for_allowlisted_casual_message():
    query_json = json.dumps({"requires_retrieval": False, "query_list": []})
    llm = FakeLLM(chat_responses=[query_json])
    retrieval = FakeRetrieval(chunks=[])
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    await svc._prepare_chat(
        ["p"],
        {
            "messages": [{"role": "user", "content": "Merci!"}],
            "metadata": {"use_map_reduce": True},
        },
    )

    assert len(retrieval.retrieve_multi_calls) == 1
    assert retrieval.retrieve_multi_calls[0]["search_queries"].query_list[0].query == "Merci!"
    assert retrieval.retrieve_multi_calls[0]["top_k"] == svc._mr_max
    assert retrieval.retrieve_multi_calls[0]["retrieval_top_k"] is None


@pytest.mark.asyncio
async def test_websearch_with_partition_fuses_docs_via_retrieve_multi():
    # #707/#740: with a partition AND websearch enabled, the document branch must
    # fuse through retrieve_multi (which honors the partition's rrf_k), NOT the
    # legacy retrieve_per_query + fuse()@60. Revert-proves _gather_rag_and_web:
    # reverting it to retrieve_per_query + fuse flips these call records and fails.
    retrieval = FakeRetrieval()
    web_result = SimpleNamespace(url="https://ex.com", title="T", content="web body", snippet="")
    svc = _svc(retrieval=retrieval, web=FakeWeb(results=[web_result]))
    result = await svc._prepare_chat(
        ["p"], {"messages": [{"role": "user", "content": "q"}], "metadata": {"websearch": True}}
    )
    web = result.web_results
    assert len(retrieval.retrieve_multi_calls) == 1  # doc branch fused via the rrf_k-aware retrieve_multi
    assert retrieval.retrieve_per_query_calls == []  # legacy per-query + fuse()@60 path NOT used
    assert web and web[0].url == "https://ex.com"  # websearch branch actually taken


@pytest.mark.asyncio
async def test_websearch_with_partition_forwards_retrieval_diagnostic_overrides():
    retrieval = FakeRetrieval()
    web_result = SimpleNamespace(url="https://ex.com", title="T", content="web body", snippet="")
    svc = _svc(retrieval=retrieval, web=FakeWeb(results=[web_result]))

    await svc._prepare_chat(
        ["p"],
        {
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {
                "websearch": True,
                "retrieval_top_k": 73,
                "retrieval_similarity_threshold": 0.35,
                "retrieval_disable_reranker": True,
                "retrieval_disable_expansion": True,
            },
        },
    )

    call = retrieval.retrieve_multi_calls[0]
    assert call["top_k"] is None
    assert call["retrieval_top_k"] == 73
    assert call["similarity_threshold"] == 0.35
    assert call["disable_reranker"] is True
    assert call["disable_expansion"] is True


@pytest.mark.asyncio
async def test_answer_system_prompt_comes_from_prompt_service():
    # Revert-proves the query seam: the payload's system message is built from
    # prompt_service.resolve_prompt("sys_prompt", ...), resolved request-time —
    # not a startup snapshot. Reverting query_service to load_template_by_key at
    # __init__ makes the marker disappear.
    class MarkerPromptService:
        def __init__(self):
            self.seen: list = []

        async def resolve_prompt(self, prompt_type, names=None):
            self.seen.append(prompt_type)
            return "MARKER-SYS::{context}"

    svc = _svc(retrieval=FakeRetrieval())  # SimpleRag → no contextualizer call
    marker = MarkerPromptService()
    svc._prompt_service = marker

    result = await svc._prepare_chat(["p"], {"messages": [{"role": "user", "content": "q"}], "metadata": {}})
    payload = result.payload

    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][0]["content"].startswith("MARKER-SYS::")
    assert "sys_prompt" in marker.seen


@pytest.mark.asyncio
async def test_generation_prompt_name_from_partition_reaches_resolver():
    # Revert-proves #12: a single owning partition's generation_prompt_names is
    # passed to resolve_prompt as the candidate name. Multi-partition / "all"
    # pass None (global default).
    class RecordingPromptService:
        def __init__(self):
            self.calls: list = []

        async def resolve_prompt(self, prompt_type, names=None):
            self.calls.append((prompt_type, tuple(names or ())))
            return "SYS::{context}"

    svc = _svc(retrieval=FakeRetrieval())
    rec = RecordingPromptService()
    svc._prompt_service = rec
    svc._config.partitions = {
        "p": _partition_cfg(generation_prompt_names={"sys_prompt": "legal"}, chat_history_depth=4)
    }

    await svc._prepare_chat(["p"], {"messages": [{"role": "user", "content": "q"}], "metadata": {}})
    assert ("sys_prompt", ("legal",)) in rec.calls

    rec.calls.clear()
    await svc._prepare_chat(["p", "q"], {"messages": [{"role": "user", "content": "q"}], "metadata": {}})
    assert ("sys_prompt", (None,)) in rec.calls  # no single owning partition


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["chat", "chat_stream", "complete"])
async def test_chat_keeps_partition_settings_when_the_cache_refreshes(entry_point):
    query_json = json.dumps({"query_list": [{"query": "rewritten"}]})
    old_llm = FakeLLM(chat_responses=[query_json])
    new_llm = FakeLLM(chat_responses=[query_json])
    factory = RecordingFactory({"old-model": old_llm, "new-model": new_llm})
    chunks = [Chunk(id=name, text=name, metadata={"_id": name}) for name in ("c1", "c2")]
    svc = _svc(mode="ChatBotRag", llm_factory=factory, retrieval=FakeRetrieval(chunks))
    old = _partition_cfg(top_n=1, chat_llm="old-model", generation_prompt_names={"sys_prompt": "old-answer"})
    new = _partition_cfg(
        top_n=2, chat_llm="new-model", chat_history_depth=1, generation_prompt_names={"sys_prompt": "new-answer"}
    )
    old.retrieval.query_contextualizer_prompt_name = "old-query"
    new.retrieval.query_contextualizer_prompt_name = "new-query"
    svc._config.partitions = {"p": old}

    prompt_names = []
    source_counts = []

    class RefreshingPromptService:
        async def resolve_prompt(self, prompt_type, names):
            prompt_names.append((prompt_type, names[0]))
            if prompt_type == "query_contextualizer":
                svc._config.partitions["p"] = new
                return "Rewrite the question"
            return "Answer from {context}"

    svc._prompt_service = RefreshingPromptService()

    def prepare_sources(docs, _web):
        source_counts.append(len(docs))
        return []

    async def request():
        kwargs = {"partitions": ["p"], "prepare_sources": prepare_sources}
        if entry_point == "complete":
            await svc.complete(payload={"prompt": "What did we agree?"}, **kwargs)
            return
        payload = {
            "messages": [
                {"role": "user", "content": "Earlier question"},
                {"role": "user", "content": "What did we agree?"},
            ]
        }
        if entry_point == "chat":
            await svc.chat(payload=payload, model_name="openrag-p", **kwargs)
        else:
            async for _ in svc.chat_stream(payload=payload, model_name="openrag-p", **kwargs):
                pass

    await request()
    await request()

    assert factory.calls == ["old-model", "new-model"]
    assert prompt_names == [
        ("query_contextualizer", "old-query"),
        ("sys_prompt", "old-answer"),
        ("query_contextualizer", "new-query"),
        ("sys_prompt", "new-answer"),
    ]
    assert source_counts == [1, 2]
    if entry_point != "complete":
        assert "Earlier question" in old_llm.chat_calls[0][0][-1]["content"]
        assert "Earlier question" not in new_llm.chat_calls[0][0][-1]["content"]


@pytest.mark.asyncio
async def test_spoken_style_metadata_swaps_the_answer_prompt():
    """`metadata.spoken_style_answer` is a public API flag (and a Chainlit
    command) that swaps the answer prompt for a voice-friendly one. Nothing
    asserted this, so the whole feature could be — and briefly was — deleted
    with the suite still green.
    """

    class RecordingPromptService:
        def __init__(self):
            self.calls: list = []

        async def resolve_prompt(self, prompt_type, names=None):
            self.calls.append((prompt_type, tuple(names or ())))
            return "SPOKEN::{context}"

    svc = _svc(retrieval=FakeRetrieval())
    rec = RecordingPromptService()
    svc._prompt_service = rec
    svc._config.partitions = {
        "p": _partition_cfg(generation_prompt_names={"spoken_style_answer": "voice"}, chat_history_depth=4)
    }

    await svc._prepare_chat(
        ["p"],
        {"messages": [{"role": "user", "content": "q"}], "metadata": {"spoken_style_answer": True}},
    )
    # The spoken-style type is resolved, and the partition may name its own.
    assert ("spoken_style_answer", ("voice",)) in rec.calls
    assert not any(call[0] == "sys_prompt" for call in rec.calls)

    # Without the flag the ordinary answer prompt is used.
    rec.calls.clear()
    await svc._prepare_chat(["p"], {"messages": [{"role": "user", "content": "q"}], "metadata": {}})
    assert any(call[0] == "sys_prompt" for call in rec.calls)
    assert not any(call[0] == "spoken_style_answer" for call in rec.calls)


@pytest.mark.asyncio
async def test_query_contextualizer_name_from_retrieval_preset_reaches_resolver():
    # query_contextualizer is selected on the partition's RETRIEVAL preset (not
    # generation prompts). A single owning partition's preset name is passed to
    # resolve_prompt; multi-partition passes None (global default).
    class RecordingPromptService:
        def __init__(self):
            self.calls: list = []

        async def resolve_prompt(self, prompt_type, names=None):
            self.calls.append((prompt_type, tuple(names or ())))
            return "CTX"

    payload = json.dumps({"query_list": [{"query": "rewritten", "temporal_filters": None}]})
    svc = _svc(llm=FakeLLM(chat_responses=[payload, payload]), mode="ChatBotRag")
    rec = RecordingPromptService()
    svc._prompt_service = rec
    svc._config.partitions = {"p": SimpleNamespace(retrieval=SimpleNamespace(query_contextualizer_prompt_name="myctx"))}

    await svc.generate_query([{"role": "user", "content": "q"}], partition=["p"])
    assert ("query_contextualizer", ("myctx",)) in rec.calls

    rec.calls.clear()
    await svc.generate_query([{"role": "user", "content": "q"}], partition=["p", "q"])
    assert ("query_contextualizer", (None,)) in rec.calls  # no single owning partition


@pytest.mark.asyncio
async def test_chat_with_valid_workspace_scopes_search_to_file_ids():
    scope = WorkspaceScope(workspace_id="w1", partition="p1", file_ids=["fa", "fb"])
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]), workspace=FakeWorkspace(scope)
    )
    await svc.chat(
        partitions=["p1"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {"workspace": "w1"}},
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    assert len(retrieval.retrieve_multi_calls) == 1
    call = retrieval.retrieve_multi_calls[0]
    assert call["partitions"] == ["p1"]
    assert call["filter_params"] == {"file_id": ["fa", "fb"]}


@pytest.mark.asyncio
async def test_chat_trace_labels_workspace_scope_for_diagnostics():
    scope = WorkspaceScope(workspace_id="w1", partition="p1", file_ids=["fa", "fb"])
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval,
        llm=FakeLLM(chat_responses=["answer [Sources: none]"]),
        workspace=FakeWorkspace(scope),
    )

    await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"workspace": "w1", "include_retrieval_trace": True},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )

    assert retrieval.retrieve_multi_calls[0]["filter_params"] == {
        "file_id": ["fa", "fb"],
        "_trace_file_scope_kind": "workspace",
    }


@pytest.mark.asyncio
async def test_chat_workspace_restricts_openrag_all_to_owning_partition():
    # "openrag-all" reaches _prepare_chat as partitions=["all"] — a workspace
    # must narrow retrieval to its single owning partition, never search
    # every accessible partition with just a file_id filter (#706).
    scope = WorkspaceScope(workspace_id="w1", partition="only-this-one", file_ids=["fa"])
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]), workspace=FakeWorkspace(scope)
    )
    await svc.chat(
        partitions=["all"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {"workspace": "w1"}},
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    call = retrieval.retrieve_multi_calls[0]
    assert call["partitions"] == ["only-this-one"]


@pytest.mark.asyncio
async def test_chat_empty_workspace_scopes_to_zero_files_not_full_partition():
    scope = WorkspaceScope(workspace_id="w1", partition="p1", file_ids=[])
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]), workspace=FakeWorkspace(scope)
    )
    await svc.chat(
        partitions=["p1"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {"workspace": "w1"}},
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    call = retrieval.retrieve_multi_calls[0]
    assert call["filter_params"] == {"file_id": []}  # must stay explicit, never None/omitted


@pytest.mark.asyncio
async def test_chat_invalid_workspace_raises_instead_of_falling_back():
    # Fail closed: an unknown/inaccessible workspace must error, never
    # silently widen the search to the full partition (#706).
    svc = _svc(workspace=FakeWorkspace(None))
    with pytest.raises(WorkspaceNotFoundError):
        await svc.chat(
            partitions=["p1"],
            payload={"messages": [{"role": "user", "content": "q"}], "metadata": {"workspace": "ghost"}},
            prepare_sources=lambda d, w: [],
            model_name="m",
        )


@pytest.mark.asyncio
async def test_chat_stream_invalid_workspace_raises_instead_of_falling_back():
    svc = _svc(workspace=FakeWorkspace(None))
    with pytest.raises(WorkspaceNotFoundError):
        async for _ in svc.chat_stream(
            partitions=["p1"],
            payload={"messages": [{"role": "user", "content": "q"}], "metadata": {"workspace": "ghost"}},
            prepare_sources=lambda d, w: [],
            model_name="m",
        ):
            pass


@pytest.mark.asyncio
async def test_chat_without_workspace_unaffected():
    retrieval = FakeRetrieval()
    svc = _svc(retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]))
    await svc.chat(
        partitions=["p1"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {}},
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    call = retrieval.retrieve_multi_calls[0]
    assert call["partitions"] == ["p1"]
    assert call["filter_params"] is None


# --------------------------------------------------------------------------- #
# attachment scoping (metadata.attachments = [{"id": ...}])
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_chat_with_valid_attachments_scopes_search_to_file_ids():
    retrieval = FakeRetrieval()
    svc = _svc(retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]))
    await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"attachments": [{"id": "fa"}, {"id": "fb"}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    call = retrieval.retrieve_multi_calls[0]
    assert call["partitions"] == ["p1"]  # attachments do NOT narrow the partition
    assert call["filter_params"] == {"file_id": ["fa", "fb"]}


@pytest.mark.asyncio
async def test_chat_trace_labels_attachment_scope_for_diagnostics():
    retrieval = FakeRetrieval()
    svc = _svc(retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]))

    await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {
                "attachments": [{"id": "fa"}],
                "include_retrieval_trace": True,
            },
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )

    assert retrieval.retrieve_multi_calls[0]["filter_params"] == {
        "file_id": ["fa"],
        "_trace_file_scope_kind": "attachment",
    }


@pytest.mark.asyncio
async def test_chat_attachments_within_workspace_scope_search_to_the_attached_files():
    # A workspace and attachments together: only the attached files that
    # belong to the workspace are searched, in attachment order, deduplicated.
    scope = WorkspaceScope(workspace_id="w1", partition="p1", file_ids=["fa", "fb", "fc"])
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]), workspace=FakeWorkspace(scope)
    )
    res = await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"workspace": "w1", "attachments": [{"id": "fc"}, {"id": "zz"}, {"id": "fa"}, {"id": "fc"}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    call = retrieval.retrieve_multi_calls[0]
    assert call["partitions"] == ["p1"]
    assert call["filter_params"] == {"file_id": ["fc", "fa"]}
    assert res["extra"]["attachments"] == ["fc", "fa"]


@pytest.mark.asyncio
async def test_chat_attachments_outside_workspace_scope_to_zero_files():
    # Fail closed: attachments foreign to the workspace must not widen the
    # search back to the whole workspace, nor to the partition.
    scope = WorkspaceScope(workspace_id="w1", partition="p1", file_ids=["fa"])
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]), workspace=FakeWorkspace(scope)
    )
    res = await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"workspace": "w1", "attachments": [{"id": "zz"}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    calls = retrieval.retrieve_multi_calls
    assert calls
    assert all(call["filter_params"] == {"file_id": []} for call in calls)
    assert res["extra"]["attachments"] == []


@pytest.mark.asyncio
async def test_chat_attachments_force_retrieval_even_when_classifier_skips():
    # Regression: an attached file must not be silently dropped just because
    # the query-classifier judges the turn conversational.
    query_json = json.dumps({"requires_retrieval": False, "query_list": []})
    llm = FakeLLM(chat_responses=[query_json, "answer [Sources: none]"])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "Thank you!"}],
            "metadata": {"attachments": [{"id": "fa"}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )

    assert len(retrieval.retrieve_multi_calls) == 1
    assert retrieval.retrieve_multi_calls[0]["filter_params"] == {"file_id": ["fa"]}


@pytest.mark.asyncio
async def test_chat_attachments_malformed_ignored():
    # Items without a usable id (or not dicts) are skipped; an all-malformed
    # attachments blob degrades to a normal unscoped chat, never raises.
    retrieval = FakeRetrieval()
    svc = _svc(retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]))
    await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"attachments": [{"nope": "x"}, "raw-string", 123, {"id": ""}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    call = retrieval.retrieve_multi_calls[0]
    assert call["filter_params"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [123, True, "abc", {"id": "x"}])
async def test_chat_attachments_scalar_payload_is_unscoped(bad):
    # A non-list attachments payload must degrade to a normal unscoped chat,
    # never raise (a scalar like 123 is not iterable).
    retrieval = FakeRetrieval()
    svc = _svc(retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]))
    await svc.chat(
        partitions=["p1"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {"attachments": bad}},
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    assert retrieval.retrieve_multi_calls[0]["filter_params"] is None


@pytest.mark.asyncio
async def test_chat_attachments_non_string_ids_ignored():
    retrieval = FakeRetrieval()
    svc = _svc(retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]))
    await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"attachments": [{"id": 123}, {"id": None}, {"id": ["x"]}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    assert retrieval.retrieve_multi_calls[0]["filter_params"] is None


@pytest.mark.asyncio
async def test_chat_empty_attachments_unaffected():
    retrieval = FakeRetrieval()
    svc = _svc(retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]))
    await svc.chat(
        partitions=["p1"],
        payload={"messages": [{"role": "user", "content": "q"}], "metadata": {"attachments": []}},
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    call = retrieval.retrieve_multi_calls[0]
    assert call["filter_params"] is None


@pytest.mark.asyncio
async def test_chat_workspace_and_attachments_both_present_attachments_narrow_the_workspace():
    # The workspace stays the authorization boundary; within it, the
    # attachments say which files the answer is generated from.
    scope = WorkspaceScope(workspace_id="w1", partition="p1", file_ids=["wsa", "wsb"])
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval, llm=FakeLLM(chat_responses=["answer [Sources: none]"]), workspace=FakeWorkspace(scope)
    )
    await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"workspace": "w1", "attachments": [{"id": "wsb"}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    call = retrieval.retrieve_multi_calls[0]
    assert call["partitions"] == ["p1"]
    assert call["filter_params"] == {"file_id": ["wsb"]}


@pytest.mark.asyncio
async def test_chat_attachments_drops_unindexed_and_reports_in_extra():
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval,
        llm=FakeLLM(chat_responses=["answer [Sources: none]"]),
        workspace=FakeWorkspace(existing={"p1": {"fa"}}),  # only fa is indexed; fb is not
    )
    chunk = await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"attachments": [{"id": "fa"}, {"id": "fb"}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    # Only the indexed id drives the filter...
    assert retrieval.retrieve_multi_calls[0]["filter_params"] == {"file_id": ["fa"]}
    # ...and the same validated list is reported back to the client in extra.
    assert chunk["extra"]["attachments"] == ["fa"]


@pytest.mark.asyncio
async def test_chat_attachments_duplicate_ids_deduped():
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval,
        llm=FakeLLM(chat_responses=["answer [Sources: none]"]),
        workspace=FakeWorkspace(existing={"p1": {"fa"}}),
    )
    chunk = await svc.chat(
        partitions=["p1"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"attachments": [{"id": "fa"}, {"id": "fa"}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    assert retrieval.retrieve_multi_calls[0]["filter_params"] == {"file_id": ["fa"]}
    assert chunk["extra"]["attachments"] == ["fa"]


@pytest.mark.asyncio
async def test_chat_stream_reports_indexed_attachments_in_extra():
    svc = _svc(workspace=FakeWorkspace(existing={"p1": {"fa"}}))  # only fa indexed in p1
    out = "".join(
        [
            line
            async for line in svc.chat_stream(
                partitions=["p1"],
                payload={
                    "messages": [{"role": "user", "content": "q"}],
                    "metadata": {"attachments": [{"id": "fa"}, {"id": "fb"}]},
                },
                prepare_sources=lambda d, w: [],
                model_name="m",
            )
        ]
    )
    assert "attachments" in out and "fa" in out
    assert "fb" not in out  # unindexed id dropped, never reported


@pytest.mark.asyncio
async def test_chat_attachments_all_partition_looks_up_any_partition():
    retrieval = FakeRetrieval()
    svc = _svc(
        retrieval=retrieval,
        llm=FakeLLM(chat_responses=["answer [Sources: none]"]),
        workspace=FakeWorkspace(existing={"p1": {"fa"}}),
    )
    chunk = await svc.chat(
        partitions=["all"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"attachments": [{"id": "fa"}, {"id": "fb"}]},
        },
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    assert retrieval.retrieve_multi_calls[0]["filter_params"] == {"file_id": ["fa"]}
    assert chunk["extra"]["attachments"] == ["fa"]


@pytest.mark.asyncio
async def test_chat_attachments_all_mixed_with_explicit_partition_raises():
    svc = _svc(workspace=FakeWorkspace(existing={"p1": {"fa"}}))
    with pytest.raises(ValueError):
        await svc.chat(
            partitions=["all", "p1"],
            payload={
                "messages": [{"role": "user", "content": "q"}],
                "metadata": {"attachments": [{"id": "fa"}]},
            },
            prepare_sources=lambda d, w: [],
            model_name="m",
        )


@pytest.mark.asyncio
async def test_complete_direct_mode_preserves_literal_source_marker():
    answer = "text body\n[Sources: none]"
    svc = _svc(llm=FakeLLM(gen_text=answer))
    out = await svc.complete(
        partitions=None,
        payload={"prompt": "do x"},
        prepare_sources=lambda d, w: [{"x": 1}] if d or w else [],
    )
    assert out["choices"][0]["text"] == answer
    assert out["extra"]["sources"] == []


@pytest.mark.asyncio
async def test_complete_conversational_request_uses_openrag_prompt_without_retrieval():
    query_json = json.dumps({"requires_retrieval": False, "query_list": []})
    llm = FakeLLM(chat_responses=[query_json], gen_text="I am OpenRAG.\n[Sources: none]")
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)

    out = await svc.complete(
        partitions=["p"],
        payload={"prompt": "Who are you?"},
        prepare_sources=lambda d, w: [],
    )

    assert retrieval.retrieve_multi_calls == []
    assert out["choices"][0]["text"] == "I am OpenRAG."
    answer_prompt = llm.generate_calls[0][0]
    assert "OpenRAG" in answer_prompt
    assert "LINAGORA" in answer_prompt
    assert "document-grounded RAG system" in answer_prompt
    assert "Who are you?" in answer_prompt


@pytest.mark.asyncio
async def test_complete_partition_request_keeps_context_and_filters_citations():
    llm = FakeLLM(gen_text="The answer is grounded.\n[Sources: 1]")
    svc = _svc(llm=llm)
    sources = [{"source_type": "document", "filename": "report.pdf"}]

    out = await svc.complete(
        partitions=["p"],
        payload={"prompt": "What does the report say?"},
        prepare_sources=lambda d, w: sources,
    )

    extra = out["extra"]
    assert out["choices"][0]["text"] == "The answer is grounded."
    assert extra["sources"] == sources
    assert extra["citations_reported"] is True
    answer_prompt = llm.generate_calls[0][0]
    assert "ctx" in answer_prompt
    assert "What does the report say?" in answer_prompt


@pytest.mark.asyncio
async def test_complete_without_citation_keeps_retrieved_sources():
    """complete()'s equivalent of test_chat_without_citation_keeps_retrieved_sources
    (#847 review: test coverage asymmetry between chat and complete)."""
    llm = FakeLLM(gen_text="A general answer with no citation marker.")
    svc = _svc(llm=llm)
    sources = [{"source_type": "document", "filename": "unrelated.pdf"}]

    out = await svc.complete(
        partitions=["p"],
        payload={"prompt": "What does the report say?"},
        prepare_sources=lambda d, w: sources,
    )

    extra = out["extra"]
    assert out["choices"][0]["text"] == "A general answer with no citation marker."
    assert extra["sources"] == sources
    assert extra["citations_reported"] is False
    assert extra["presented_sources"] == sources
    assert extra["cited_sources"] == []


@pytest.mark.asyncio
async def test_chat_stream_yields_sse_and_done():
    svc = _svc(llm=FakeLLM())
    lines = []
    async for line in svc.chat_stream(
        partitions=None,
        payload={"messages": [{"role": "user", "content": "hi"}], "metadata": {}},
        prepare_sources=lambda d, w: [],
        model_name="m",
    ):
        lines.append(line)
    assert any("[DONE]" in ln for ln in lines)


@pytest.mark.asyncio
async def test_chat_stream_emits_trace_only_in_terminal_metadata():
    svc = _svc(llm=FakeLLM())
    lines = [
        line
        async for line in svc.chat_stream(
            partitions=["p"],
            payload={
                "messages": [{"role": "user", "content": "original"}],
                "metadata": {"include_retrieval_trace": True},
            },
            prepare_sources=lambda _d, _w: [],
            model_name="m",
            request_id="stream-request-id",
        )
    ]
    chunks = [
        json.loads(line[len("data: ") :])
        for line in lines
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    ]

    assert all("retrieval_trace" not in chunk.get("extra", {}) for chunk in chunks[:-1])
    assert chunks[-1]["extra"]["retrieval_trace"]["original_query"] == "original"
    assert chunks[-1]["extra"]["retrieval_trace"]["request_id"] == "stream-request-id"


@pytest.mark.asyncio
async def test_chat_stream_direct_trace_marks_contextualization_not_run():
    svc = _svc(llm=FakeLLM())

    lines = [
        line
        async for line in svc.chat_stream(
            partitions=None,
            payload={
                "messages": [{"role": "user", "content": "hi"}],
                "metadata": {"include_retrieval_trace": True},
            },
            prepare_sources=lambda _d, _w: [],
            model_name="m",
        )
    ]
    terminal = next(
        json.loads(line[len("data: ") :])
        for line in reversed(lines)
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    )

    trace = terminal["extra"]["retrieval_trace"]
    stages = {stage["name"]: stage for stage in trace["stages"]}
    assert trace["contextualization"]["subqueries"] == []
    assert stages["original_query"]["status"] == "complete"
    assert stages["contextualized_query"]["status"] == "not_run"


@pytest.mark.asyncio
async def test_chat_stream_finalizes_trace_after_upstream_stream_closes(monkeypatch):
    state = {"stream_closed": False}

    class LifecycleLLM(FakeLLM):
        async def stream_chat(self, messages, **kwargs):
            try:
                yield 'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                yield "data: [DONE]\n\n"
            finally:
                state["stream_closed"] = True

    monkeypatch.setattr(qs.time, "perf_counter", lambda: 5.0 if state["stream_closed"] else 1.0)
    svc = _svc(llm=LifecycleLLM())

    lines = [
        line
        async for line in svc.chat_stream(
            partitions=None,
            payload={
                "messages": [{"role": "user", "content": "original"}],
                "metadata": {"include_retrieval_trace": True},
            },
            prepare_sources=lambda _d, _w: [],
            model_name="m",
        )
    ]
    terminal = next(
        json.loads(line[len("data: ") :])
        for line in reversed(lines)
        if line.startswith("data: ") and line.strip() != "data: [DONE]"
    )

    assert state["stream_closed"] is True
    assert terminal["extra"]["retrieval_trace"]["timings"]["total"] == 4.0


@pytest.mark.asyncio
async def test_empty_casual_trace_records_the_actual_no_retrieval_decision():
    svc = _svc(mode="ChatBotRag", llm=FakeLLM(chat_responses=["answer"]))

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": ""}],
            "metadata": {"include_retrieval_trace": True},
        },
        prepare_sources=lambda _d, _w: [],
        model_name="m",
    )

    context = out["extra"]["retrieval_trace"]["contextualization"]
    assert context["intent"] == "empty"
    assert context["requires_retrieval"] is False
    assert context["subqueries"] == []


# --------------------------------------------------------------------------- #
# map-reduce
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_map_reduce_keeps_relevant_drops_irrelevant():
    rel = json.dumps({"relevancy": True, "summary": "kept"})
    irr = json.dumps({"relevancy": False, "summary": ""})
    svc = _svc(llm=FakeLLM(chat_responses=[rel, irr]))
    docs = [
        Chunk(id="a", text="A", metadata={"_id": "a"}).to_langchain(),
        Chunk(id="b", text="B", metadata={"_id": "b"}).to_langchain(),
    ]
    out = await svc._map_reduce("q", docs)
    assert len(out) == 1
    assert out[0].page_content == "kept"


@pytest.mark.asyncio
async def test_chat_all_retrieved_sources_survives_map_reduce_replacement():
    """#847 follow-up review: map-reduce replaces `docs` with LLM-generated
    summaries before the prompt is built. all_retrieved_sources must still
    reflect what retrieval actually returned, not those summaries."""
    chunks = [
        Chunk(id="c1", text="original text one", metadata={"_id": "c1"}),
        Chunk(id="c2", text="original text two", metadata={"_id": "c2"}),
    ]
    rel1 = json.dumps({"relevancy": True, "summary": "summary one"})
    rel2 = json.dumps({"relevancy": True, "summary": "summary two"})
    answer = "Grounded answer. [Sources: 1, 2]"
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=FakeLLM(chat_responses=[rel1, rel2, answer]))

    out = await svc.chat(
        partitions=["p"],
        payload={
            "messages": [{"role": "user", "content": "q"}],
            "metadata": {"use_map_reduce": True, "include_all_retrieved_sources": True},
        },
        prepare_sources=lambda d, w: [{"id": doc.metadata.get("_id"), "text": doc.page_content} for doc in d],
        model_name="m",
    )

    extra = out["extra"]
    # What the LLM actually saw and cited: the map-reduce summaries.
    assert extra["sources"] == [
        {"id": "c1", "text": "summary one"},
        {"id": "c2", "text": "summary two"},
    ]
    # The real retrieval, unreplaced by summarization.
    assert extra["all_retrieved_sources"] == [
        {"id": "c1", "text": "original text one"},
        {"id": "c2", "text": "original text two"},
    ]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def test_json_slice_extracts_object():
    assert qs._json_slice('noise {"a": 1} trailing') == '{"a": 1}'


def test_dedupe_web_preserves_first_seen():
    a = SimpleNamespace(url="https://example.test/one")
    b = SimpleNamespace(url="https://example.test/one")
    c = SimpleNamespace(url="https://example.test/two")
    assert qs._dedupe_web([[a, b], [c]]) == [a, c]


def test_dedupe_web_drops_invalid_urls_before_source_numbering():
    invalid = SimpleNamespace(url="javascript:alert(1)")
    valid = SimpleNamespace(url="https://example.test/evidence")

    assert qs._dedupe_web([[invalid, valid]]) == [valid]


def test_sampling_strips_transport_keys():
    out = qs._sampling({"messages": [], "stream": True, "model": "m", "temperature": 0.5})
    assert out == {"temperature": 0.5}


# --------------------------------------------------------------------------- #
# _sanitize_messages
# --------------------------------------------------------------------------- #


def test_sanitize_valid_alternating_unchanged():
    """Valid alternating history → identical output."""
    msgs = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": "again"},
    ]
    assert QueryService._sanitize_messages(msgs) == msgs


def test_sanitize_empty_content_replaced_with_placeholder():
    """Empty assistant content → replaced with NO_CONTENT, alternation preserved."""
    msgs = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": ""},
        {"role": "user", "content": "second"},
    ]
    out = QueryService._sanitize_messages(msgs)
    assert len(out) == 3
    assert out[1]["role"] == "assistant"
    assert out[1]["content"] == "NO_CONTENT"


def test_sanitize_whitespace_only_replaced():
    """Whitespace-only assistant content → replaced with NO_CONTENT."""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "   "},
    ]
    out = QueryService._sanitize_messages(msgs)
    assert out[1]["content"] == "NO_CONTENT"


def test_sanitize_no_content_key_replaced():
    """Assistant with no 'content' key → replaced with NO_CONTENT, other keys kept."""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "name": "bot"},
    ]
    out = QueryService._sanitize_messages(msgs)
    assert out[1]["content"] == "NO_CONTENT"
    assert out[1]["name"] == "bot"


def test_sanitize_empty_list_content_replaced():
    """Empty multimodal content list → treated as empty, replaced with NO_CONTENT."""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": []},
    ]
    out = QueryService._sanitize_messages(msgs)
    assert out[1]["content"] == "NO_CONTENT"


def test_sanitize_assistant_with_tool_calls_untouched():
    """Empty assistant content is legitimate when carrying tool_calls → untouched."""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function"}]},
    ]
    out = QueryService._sanitize_messages(msgs)
    assert out == msgs


def test_sanitize_assistant_with_function_call_untouched():
    """Empty assistant content is legitimate when carrying function_call → untouched."""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": None, "function_call": {"name": "f"}},
    ]
    out = QueryService._sanitize_messages(msgs)
    assert out == msgs


def test_sanitize_empty_user_not_touched():
    """User message with empty content → kept as-is (only assistant is patched)."""
    msgs = [{"role": "user", "content": ""}]
    assert QueryService._sanitize_messages(msgs) == msgs


def test_sanitize_multiple_empty_assistants_all_replaced():
    """Multiple empty assistants → all replaced, alternation intact."""
    msgs = [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": ""},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": ""},
        {"role": "user", "content": "u3"},
    ]
    out = QueryService._sanitize_messages(msgs)
    assert len(out) == 5
    assert out[1]["content"] == "NO_CONTENT"
    assert out[3]["content"] == "NO_CONTENT"


def test_sanitize_multimodal_content_untouched():
    """Non-empty multimodal content list → never replaced."""
    msgs = [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "http://x"}}]},
        {"role": "assistant", "content": [{"type": "text", "text": "desc"}]},
    ]
    assert QueryService._sanitize_messages(msgs) == msgs


def test_sanitize_empty_list():
    """Empty input → empty output."""
    assert QueryService._sanitize_messages([]) == []


def test_sanitize_system_message_preserved():
    """System message in head → preserved untouched."""
    msgs = [
        {"role": "system", "content": "You are an assistant."},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ]
    assert QueryService._sanitize_messages(msgs) == msgs


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [*sorted(qs.CASUAL_MESSAGES), "   ?! 👋   "])
async def test_allowlisted_or_normalized_empty_chat_bypasses_contextualization_and_retrieval(message):
    llm = FakeLLM(chat_responses=[json.dumps({"requires_retrieval": True, "query_list": [{"query": "wrong"}]})])
    retrieval = FakeRetrieval()
    svc = _svc(llm=llm, retrieval=retrieval, mode="ChatBotRag")

    result = await svc._prepare_chat(["p"], {"messages": [{"role": "user", "content": message}], "metadata": {}})

    policy = qs.casual_message_policy(message)
    assert policy is not None
    if not qs.normalize_casual_message(message):
        assert policy == qs.CasualMessagePolicy("empty", "en")
    assert llm.chat_calls == []
    assert retrieval.retrieve_multi_calls == []
    assert result.docs == []
    assert result.web_results == []
    assert result.payload["messages"][0]["role"] == "system"


def test_split_leading_system_prompt_tolerates_content_free_system_turn():
    """``OpenAIMessage`` allows a null content and the router dumps with
    ``exclude_none=True``, so a leading system message can reach here with no
    ``content`` key at all. Reading it unguarded raised KeyError — a 500 on a
    request the schema had just accepted.
    """
    raw = [
        {"role": "system"},
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "hi"},
    ]

    pinned, rest = qs._split_leading_system_prompt(raw, raw)

    # The content-free turn is still consumed by the leading run (stripped from
    # the history) — it just contributes nothing to the pinned prompt.
    assert pinned == "be terse"
    assert rest == [{"role": "user", "content": "hi"}]


def test_split_leading_system_prompt_returns_none_when_every_system_turn_is_empty():
    """A leading run made only of content-free system messages pins nothing,
    rather than joining empty strings into a blank custom prompt.
    """
    raw = [{"role": "system"}, {"role": "system", "content": ""}, {"role": "user", "content": "hi"}]

    pinned, rest = qs._split_leading_system_prompt(raw, raw)

    assert pinned is None
    assert rest == [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize(
    ("message", "normalized"),
    [
        ("Bonjour ! 👋", "bonjour"),
        ("BONJOUR", "bonjour"),
        ("Hey, how are you?", "hey how are you"),
        ("Merci.", "merci"),
        ("THANK YOU!", "thank you"),
        ("   ?! 👋   ", ""),
        ("Bonjour, qu’est-ce qu’OpenRAG ?", "bonjour qu est ce qu openrag"),
        ("  ÉTÉ\t東京  １２３  ", "été 東京 123"),
        ("👩‍💻 ❤️ 1️⃣", "1"),
    ],
)
def test_normalize_casual_message_preserves_words_while_removing_symbols_and_punctuation(message, normalized):
    assert qs.normalize_casual_message(message) == normalized


@pytest.mark.parametrize(
    ("message", "intent", "language"),
    [
        ("bonjour", "greeting", "fr"),
        ("salut", "greeting", "fr"),
        ("hello", "greeting", "en"),
        ("hey", "greeting", "en"),
        ("comment allez vous", "greeting", "fr"),
        ("how are you", "greeting", "en"),
        ("hey how are you", "greeting", "en"),
        ("comment pouvez-vous m'aider ?", "capability", "fr"),
        ("how can you help me", "capability", "en"),
        ("what can you do", "capability", "en"),
        ("merci", "gratitude", "fr"),
        ("thank you", "gratitude", "en"),
        ("au revoir", "farewell", "fr"),
        ("bye", "farewell", "en"),
    ],
)
def test_casual_message_policy_classifies_every_allowlisted_expression(message, intent, language):
    policy = qs.casual_message_policy(message)

    assert policy is not None
    assert policy.intent == intent
    assert policy.language == language


@pytest.mark.parametrize(
    "message",
    [
        "Bonjour, qu’est-ce qu’OpenRAG ?",
        "Hello, summarize the uploaded document.",
        "Merci, mais que dit le rapport sur ce problème ?",
        "Albendazole is used to treat lymphatic filariasis.",
        "OpenRAG utilise Milvus.",
        "say hello",
        "How can you help me with Product A revenue?",
        "What can you do with the uploaded report?",
    ],
)
def test_casual_message_policy_requires_an_exact_complete_message_match(message):
    assert qs.casual_message_policy(message) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream"])
@pytest.mark.parametrize("intent", ["greeting", "capability"])
async def test_factual_chat_retrieves_when_contextualizer_mislabels_it_casual(operation, intent):
    message = "Puis-je saisir l'administration par voie électronique ?"
    llm = FakeLLM(chat_responses=[json.dumps({"intent": intent, "requires_retrieval": False, "query_list": []})])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)
    kwargs = {
        "partitions": ["p"],
        "payload": {
            "messages": [{"role": "user", "content": message}],
            "metadata": {"include_all_retrieved_sources": True},
        },
        "prepare_sources": lambda docs, web: [{"id": doc.metadata["_id"]} for doc in docs],
        "model_name": "m",
    }

    if operation == "chat_stream":
        events = [
            json.loads(line[6:])
            async for line in svc.chat_stream(**kwargs)
            if line.startswith("data: ") and line.strip() != "data: [DONE]"
        ]
        extra = next(event["extra"] for event in reversed(events) if event.get("extra"))
    else:
        extra = (await svc.chat(**kwargs))["extra"]

    assert len(retrieval.retrieve_multi_calls) == 1
    assert retrieval.retrieve_multi_calls[0]["search_queries"].query_list[0].query == message
    assert extra["all_retrieved_sources"] == [{"id": "c1"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["chat", "chat_stream"])
@pytest.mark.parametrize("require_retrieval", [True, False, None, "true", 1])
async def test_partition_chat_retrieves_factual_statement_regardless_of_classifier_or_metadata(
    operation, require_retrieval
):
    claim = "A deficiency of vitamin B12 increases blood levels of homocysteine."
    llm = FakeLLM(chat_responses=[json.dumps({"requires_retrieval": False, "query_list": []})])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)
    metadata = {"include_all_retrieved_sources": True}
    if require_retrieval is not None:
        metadata["require_retrieval"] = require_retrieval
    payload = {"metadata": metadata}
    payload["messages"] = [{"role": "user", "content": claim}]
    kwargs = {
        "partitions": ["p"],
        "payload": payload,
        "prepare_sources": lambda docs, web: [{"id": d.metadata["_id"]} for d in docs],
        "model_name": "m",
    }
    if operation == "chat_stream":
        events = [
            json.loads(line[6:])
            async for line in svc.chat_stream(**kwargs)
            if line.startswith("data: ") and line.strip() != "data: [DONE]"
        ]
        extra = next(event["extra"] for event in reversed(events) if event.get("extra"))
    else:
        extra = (await getattr(svc, operation)(**kwargs))["extra"]

    assert len(retrieval.retrieve_multi_calls) == 1
    call = retrieval.retrieve_multi_calls[0]
    assert call["partitions"] == ["p"]
    assert call["search_queries"].query_list[0].query == claim
    assert extra["all_retrieved_sources"] == [{"id": "c1"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("require_retrieval", [True, False, None, "true", 1])
async def test_text_completion_retrieval_remains_opt_in(require_retrieval):
    claim = "A deficiency of vitamin B12 increases blood levels of homocysteine."
    llm = FakeLLM(chat_responses=[json.dumps({"requires_retrieval": False, "query_list": []})])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)
    metadata = {"include_all_retrieved_sources": True}
    if require_retrieval is not None:
        metadata["require_retrieval"] = require_retrieval

    extra = (
        await svc.complete(
            partitions=["p"],
            payload={"prompt": claim, "metadata": metadata},
            prepare_sources=lambda docs, web: [{"id": d.metadata["_id"]} for d in docs],
        )
    )["extra"]

    if require_retrieval is True:
        assert len(retrieval.retrieve_multi_calls) == 1
        assert retrieval.retrieve_multi_calls[0]["search_queries"].query_list[0].query == claim
        assert extra["all_retrieved_sources"] == [{"id": "c1"}]
    else:
        assert retrieval.retrieve_multi_calls == []
        assert extra["all_retrieved_sources"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["Hello!", "How can you help me?", "  ?! 👋  "])
@pytest.mark.parametrize("require_retrieval", [True, False, None, "true", 1])
async def test_only_explicit_json_true_forces_retrieval_for_casual_or_normalized_empty_chat(message, require_retrieval):
    llm = FakeLLM(chat_responses=[json.dumps({"requires_retrieval": False, "query_list": []})])
    retrieval = FakeRetrieval()
    svc = _svc(mode="ChatBotRag", llm=llm, retrieval=retrieval)
    metadata = {}
    if require_retrieval is not None:
        metadata["require_retrieval"] = require_retrieval

    await svc._prepare_chat(
        ["p"],
        {"messages": [{"role": "user", "content": message}], "metadata": metadata},
    )

    if require_retrieval is True:
        assert len(llm.chat_calls) == 1
        assert len(retrieval.retrieve_multi_calls) == 1
        assert retrieval.retrieve_multi_calls[0]["search_queries"].query_list[0].query == message
    else:
        assert llm.chat_calls == []
        assert retrieval.retrieve_multi_calls == []


@pytest.mark.asyncio
async def test_require_retrieval_preserves_workspace_scope():
    retrieval = FakeRetrieval()
    svc = _svc(
        mode="ChatBotRag",
        retrieval=retrieval,
        llm=FakeLLM(chat_responses=[json.dumps({"requires_retrieval": False, "query_list": []})]),
        workspace=FakeWorkspace(scope=WorkspaceScope(workspace_id="w1", partition="p1", file_ids=["allowed-file"])),
    )
    await svc._prepare_chat(
        ["p1", "p2"],
        {
            "messages": [{"role": "user", "content": "Verify this claim."}],
            "metadata": {"require_retrieval": True, "workspace": "w1"},
        },
    )
    call = retrieval.retrieve_multi_calls[0]
    assert call["partitions"] == ["p1"]
    assert call["filter_params"] == {"file_id": ["allowed-file"]}


@pytest.mark.asyncio
async def test_require_retrieval_does_not_bypass_missing_workspace():
    retrieval = FakeRetrieval()
    svc = _svc(
        mode="ChatBotRag",
        retrieval=retrieval,
        workspace=FakeWorkspace(scope=None),
        llm=FakeLLM(chat_responses=[json.dumps({"requires_retrieval": False, "query_list": []})]),
    )
    with pytest.raises(WorkspaceNotFoundError):
        await svc._prepare_chat(
            ["p"],
            {
                "messages": [{"role": "user", "content": "Verify this claim."}],
                "metadata": {"require_retrieval": True, "workspace": "missing"},
            },
        )
    assert retrieval.retrieve_multi_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("has_query", [False, True])
async def test_require_retrieval_keeps_generated_filters_and_allows_no_matches(has_query):
    query = {
        "query": "papers published in 2020",
        "temporal_filters": [
            {"field": "created_at", "operator": ">=", "value": "2020-01-01T00:00:00+00:00"},
        ],
    }
    retrieval = FakeRetrieval(chunks=[])
    svc = _svc(
        mode="ChatBotRag",
        retrieval=retrieval,
        llm=FakeLLM(
            chat_responses=[
                json.dumps(
                    {
                        "requires_retrieval": has_query,
                        "query_list": [query] if has_query else [],
                    }
                )
            ]
        ),
    )
    result = await svc._prepare_chat(
        ["p"],
        {
            "messages": [{"role": "user", "content": "Find papers from 2020."}],
            "metadata": {"require_retrieval": True},
        },
    )
    assert len(retrieval.retrieve_multi_calls) == 1
    if has_query:
        generated = retrieval.retrieve_multi_calls[0]["search_queries"].query_list[0]
        assert generated.query == query["query"]
        assert generated.to_milvus_filter()
    assert result.docs == []
    assert result.retrieved_docs == []


@pytest.mark.asyncio
async def test_generate_query_hands_the_contextualizer_precomputed_calendar_anchors():
    """ "Last week" must reach Milvus as Monday-to-Monday. Mistral Small resolved
    it to the past seven days when left to do the arithmetic, so the system
    prompt now carries the boundaries pre-computed through the template's
    ``{calendar_anchors}`` placeholder.
    """
    payload = json.dumps({"requires_retrieval": True, "query_list": [{"query": "q", "temporal_filters": None}]})
    llm = FakeLLM(chat_responses=[payload])
    svc = _svc(llm=llm, mode="ChatBotRag")

    await svc.generate_query([{"role": "user", "content": "résume mes échanges de la semaine dernière"}])

    system = llm.chat_calls[0][0][0]
    assert system["role"] == "system"
    assert "Calendar anchors (use verbatim, do not recompute)" in system["content"]
    assert "- last week [" in system["content"]
    # The bundled template points its resolution rules at those anchors.
    assert "copy the matching anchor under Current date verbatim" in system["content"]


@pytest.mark.asyncio
async def test_generate_query_reads_the_clock_in_utc(monkeypatch):
    """23:30 UTC on the 16th is already the 17th in Paris. The anchors are
    compared against UTC ``created_at`` timestamps, so the day must come from
    the UTC clock, not the host's local one, and the boundaries the model
    copies must already carry the ``+00:00`` the Milvus filter requires.
    """
    instant = datetime(2026, 9, 16, 23, 30, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is not UTC:
                raise AssertionError("generate_query must read the UTC clock")
            return instant

    monkeypatch.setattr(qs, "datetime", FrozenDatetime)
    payload = json.dumps({"requires_retrieval": True, "query_list": [{"query": "q", "temporal_filters": None}]})
    llm = FakeLLM(chat_responses=[payload])
    svc = _svc(llm=llm, mode="ChatBotRag")

    await svc.generate_query([{"role": "user", "content": "what did I receive today?"}])

    system = llm.chat_calls[0][0][0]["content"]
    assert "Current date: Wednesday, September 16, 2026, 23:30:00" in system
    assert "- today 2026-09-16T00:00:00+00:00, tomorrow 2026-09-17T00:00:00+00:00" in system
    assert "- last week [2026-09-07, 2026-09-14)" in system


# --------------------------------------------------------------------------- #
# a conversation ending with the results of tool calls (an agentic loop)
# --------------------------------------------------------------------------- #

_TOOL_TURN = [
    {"role": "user", "content": "Reply to the last email of Claire"},
    {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function"}]},
    {"role": "tool", "tool_call_id": "c1", "content": "2 emails: ..."},
]


def test_history_window_keeps_the_latest_message_of_the_user():
    messages = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "ok"}, *_TOOL_TURN]
    assert qs._history_window(messages, 2) == _TOOL_TURN, "widened to the request the results serve"
    assert qs._history_window(messages, 10) == messages
    assert qs._history_window(messages, 3) == _TOOL_TURN


def test_history_window_never_opens_on_a_tool_result():
    messages = [*_TOOL_TURN, {"role": "assistant", "content": "Claire wrote..."}, {"role": "user", "content": "thanks"}]
    assert qs._history_window(messages, 3) == messages[3:], "the result cut from its call is dropped"
    assert qs._history_window([{"role": "tool", "content": "x"}], 4) == []


@pytest.mark.asyncio
async def test_generate_query_searches_the_request_of_the_user_not_the_tool_result():
    svc = _svc(mode="SimpleRag")
    sq = await svc.generate_query(_TOOL_TURN)
    assert sq.query_list[0].query == "Reply to the last email of Claire"


@pytest.mark.asyncio
async def test_generate_query_leaves_the_tool_results_out_of_the_history():
    llm = FakeLLM(chat_responses=['{"requires_retrieval": true, "query_list": [{"query": "q"}]}'])
    svc = _svc(llm=llm, mode="ChatBotRag")
    await svc.generate_query(_TOOL_TURN)
    history = llm.chat_calls[0][0][1]["content"]
    assert "2 emails" not in history, "the data the app gave do not shape the search"
    assert "user: Reply to the last email of Claire" in history


@pytest.mark.asyncio
async def test_chat_after_a_tool_result_retrieves_for_a_short_request():
    retrieval = FakeRetrieval()
    llm = FakeLLM(chat_responses=["Claire asks..."])
    svc = _svc(retrieval=retrieval, llm=llm, mode="SimpleRag")
    # "thanks" alone is a casual message answered without retrieval; the result
    # of a tool call is not a casual turn
    messages = [{"role": "user", "content": "thanks"}, *_TOOL_TURN[1:]]
    out = await svc.chat(
        partitions=["p"],
        payload={"messages": messages, "metadata": {}},
        prepare_sources=lambda d, w: [{"source_type": "document"}] if d or w else [],
        model_name="m1",
    )
    assert len(retrieval.retrieve_multi_calls) == 1
    sent = llm.chat_calls[-1][0]
    assert sent[-1]["role"] == "tool"
    assert out["choices"][0]["message"]["content"].startswith("Claire asks")


# --------------------------------------------------------------------------- #
# Temporal answers: the model sees each source's creation date
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_chat_context_carries_each_sources_file_and_creation_date():
    """ "Summarize the last meeting I had" is only answerable if the model can
    tell yesterday's notes from last year's: every dated source gets a
    provenance line under its ``[Source N]`` marker; an undated one gets none."""
    chunks = [
        Chunk(
            id="new",
            text="notes of the 22nd",
            metadata={"_id": "new", "filename": "Résumé.md", "created_at": "2026-09-22T14:51:30Z"},
        ),
        Chunk(id="bare", text="undated text", metadata={"_id": "bare"}),
    ]
    llm = FakeLLM(chat_responses=["answer [Sources: 1]"])
    svc = _svc(retrieval=FakeRetrieval(chunks=chunks), llm=llm)
    await svc.chat(
        partitions=["p"],
        payload={"messages": [{"role": "user", "content": "summarize the last meeting"}]},
        prepare_sources=lambda d, w: [],
        model_name="m",
    )
    system = llm.chat_calls[-1][0][0]["content"]
    assert "[Source 1]\nCreated: 2026-09-22 14:51 UTC | File: Résumé.md\nnotes of the 22nd" in system
    assert "[Source 2]\nundated text" in system


@pytest.mark.asyncio
async def test_generate_query_keeps_the_contextualizers_date_order():
    payload = json.dumps(
        {
            "intent": "other",
            "requires_retrieval": True,
            "query_list": [{"query": "meeting notes", "temporal_filters": None, "date_order": "newest"}],
        }
    )
    svc = _svc(llm=FakeLLM(chat_responses=[payload]), mode="ChatBotRag")
    out = await svc.generate_query([{"role": "user", "content": "résume le dernier meeting que j'ai eu"}])
    assert out.query_list[0].date_order == "newest"
    assert out.date_order == "newest"


def test_query_json_hint_leaves_the_temporal_fields_open():
    """The hint is the last thing the model reads; a literal ``null`` there was
    copied verbatim and the date rules never fired."""
    assert '"temporal_filters": null' not in qs._QUERY_JSON_HINT
    assert '"date_order"' in qs._QUERY_JSON_HINT


def _dated(cid: str, created_at: str) -> Chunk:
    return Chunk(id=cid, text=f"text of {cid}", metadata={"_id": cid, "created_at": created_at})


# In relevance order: the best match is the oldest, the loosest one the newest.
_BY_RELEVANCE = [
    _dated("best", "2026-01-10T00:00:00Z"),
    _dated("mid", "2026-06-10T00:00:00Z"),
    _dated("loose", "2026-10-01T00:00:00Z"),
]


def _service_with_orders(orders):
    svc = _svc(retrieval=FakeRetrieval(chunks=_BY_RELEVANCE))
    svc._config.partitions = {"p": _partition_cfg(top_n=2)}

    async def generate_query(*_args, **_kwargs):
        return SearchQueries(query_list=[Query(query=f"q{i}", date_order=order) for i, order in enumerate(orders)])

    svc.generate_query = generate_query
    return svc


def _in_reading_order(text: str, ids: list[str]) -> bool:
    positions = [text.index(f"text of {cid}") for cid in ids]
    return positions == sorted(positions)


@pytest.mark.parametrize(
    ("orders", "shown"),
    [(["newest"], ["mid", "best"]), (["oldest"], ["best", "mid"]), (["newest", "oldest"], ["best", "mid"])],
)
@pytest.mark.asyncio
async def test_prepare_chat_selects_sources_by_relevance_and_shows_them_by_date(orders, shown):
    out = await _service_with_orders(orders)._prepare_chat(
        ["p"], {"messages": [{"role": "user", "content": "q"}], "metadata": {}}
    )
    assert [doc.metadata["_id"] for doc in out.docs] == shown, "the citation numbers index into this order"
    system = out.payload["messages"][0]["content"]
    assert _in_reading_order(system, shown)
    assert "text of loose" not in system, "a newer but looser match never takes a better one's place"


@pytest.mark.asyncio
async def test_prepare_completions_selects_sources_by_relevance_and_shows_them_by_date():
    payload, docs, _retrieved = await _service_with_orders(["newest"])._prepare_completions(
        ["p"], {"prompt": "q", "metadata": {}}
    )
    assert [doc.metadata["_id"] for doc in docs] == ["mid", "best"]
    assert _in_reading_order(payload["prompt"], ["mid", "best"])
    assert "text of loose" not in payload["prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry_point", "trace_enabled"),
    [("chat", False), ("chat", True), ("chat_stream", False), ("chat_stream", True), ("complete", False)],
)
async def test_chat_retrieval_keeps_the_partition_settings_from_request_start(entry_point, trace_enabled):
    from test_retrieval_service import _grouping_svc
    from test_retrieval_service import _partition as retrieval_partition

    retrieval, searchers = _grouping_svc(
        [retrieval_partition(name="support", embedder="embed-a", retrieval=RetrievalPipelineConfig(top_n=1))],
        {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"},
    )
    built_top_ns = []
    build_pipeline = retrieval._pipeline_from_settings

    async def record_pipeline_top_n(*args, **kwargs):
        result = await build_pipeline(*args, **kwargs)
        built_top_ns.append(result[0].reranker_top_k)
        return result

    retrieval._pipeline_from_settings = record_pipeline_top_n
    query_json = json.dumps({"query_list": [{"query": "project schedule"}]})

    class RefreshingLLM(FakeLLM):
        async def chat(self, messages, **kwargs):
            if kwargs.get("response_format"):
                retrieval._config.partitions["support"] = retrieval_partition(
                    name="support", embedder="embed-b", retrieval=RetrievalPipelineConfig(top_n=3)
                )
            return await super().chat(messages, **kwargs)

    service = _svc(llm=RefreshingLLM(chat_responses=[query_json]), retrieval=retrieval, mode="ChatBotRag")
    service._config.partitions = retrieval._config.partitions
    args = {"partitions": ["support"], "prepare_sources": lambda *_: []}

    async def request():
        if entry_point == "complete":
            await service.complete(payload={"prompt": "What is the project schedule?"}, **args)
        else:
            payload = {
                "messages": [{"role": "user", "content": "What is the project schedule?"}],
                "metadata": {"include_retrieval_trace": trace_enabled},
            }
            if entry_point == "chat":
                await service.chat(payload=payload, model_name="openrag-support", **args)
            else:
                async for _ in service.chat_stream(payload=payload, model_name="openrag-support", **args):
                    pass

    await request()
    assert searchers["embed-a"].search_calls
    assert "embed-b" not in searchers

    await request()
    assert searchers["embed-b"].search_calls
    assert built_top_ns == [1, 3]
