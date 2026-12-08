"""Unit tests for the token budget (:mod:`api.dependencies.token_budget`) and the
answering endpoint's window (:mod:`api.dependencies.model_limits`).

The test file lives at openrag/ (not under api/routers/user/) because a
file named ``routers/test_*.py`` would shadow the third-party
``openai`` package during import resolution, causing a circular import.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

# Prevent Ray from scanning the working directory (which may contain
# permission-restricted folders like db/).
import ray  # noqa: E402

if not ray.is_initialized():
    ray.init(runtime_env={"working_dir": None}, ignore_reinit_error=True)

from api.dependencies.token_budget import validate_tokens_limit  # noqa: E402
from api.schemas.user.chat import OpenAIChatCompletionRequest, OpenAICompletionRequest  # noqa: E402
from core.utils.exceptions import ServiceUnavailableError  # noqa: E402


def fake_length_function(text: str) -> int:
    """Deterministic token counter: one token per whitespace-separated word."""
    return len(text.split())


@pytest.fixture(autouse=True)
def _mock_get_num_tokens():
    with patch("api.dependencies.token_budget.get_num_tokens", return_value=fake_length_function):
        yield


@pytest.fixture(autouse=True)
def _restore_probe_pending(monkeypatch):
    """Invalidation flips a module-level flag; keep it from leaking into other tests."""
    import api.dependencies.model_limits as model_limits

    monkeypatch.setattr(model_limits, "_max_model_tokens_pending", False)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _chat_request(content: str, max_tokens: int = 1024) -> OpenAIChatCompletionRequest:
    return OpenAIChatCompletionRequest(
        messages=[{"role": "user", "content": content}],
        max_tokens=max_tokens,
    )


def _completion_request(prompt: str, max_tokens: int = 512) -> OpenAICompletionRequest:
    return OpenAICompletionRequest(
        prompt=prompt,
        max_tokens=max_tokens,
    )


def test_make_sse_error_envelope():
    """Streaming half of the availability-preflight removal's error contract:
    once headers are flushed a down/errored LLM can't change the HTTP status,
    so the failure is emitted as an OpenAI-shaped SSE ``error`` event followed
    by ``[DONE]`` (the response stays 200). Pin that envelope so the contract
    can't silently regress."""
    import json

    from api.routers.user.chat import _make_sse_error

    out = _make_sse_error("cannot reach LLM", "INFERENCE_CONNECTION_ERROR")
    assert out.endswith("data: [DONE]\n\n")
    payload = json.loads(out.split("data: ", 1)[1].split("\n\n", 1)[0])
    assert payload == {
        "error": {
            "message": "cannot reach LLM",
            "type": "error",
            "param": None,
            "code": "INFERENCE_CONNECTION_ERROR",
        }
    }


# ---------------------------------------------------------------------------
# Parametrized: both request types
# ---------------------------------------------------------------------------


class TestValidateTokensLimit:
    """Tests for validate_tokens_limit()."""

    @pytest.mark.parametrize(
        "request_factory, content_tokens, max_tokens, limit, expected_valid",
        [
            # Chat: well under limit
            (_chat_request, 10, 100, 500, True),
            # Chat: exactly at limit (tokens + 4 overhead per message + max_tokens)
            (_chat_request, 10, 100, 114, True),
            # Chat: one over limit
            (_chat_request, 10, 100, 113, False),
            # Completion: well under limit
            (_completion_request, 10, 50, 500, True),
            # Completion: exactly at limit
            (_completion_request, 10, 50, 60, True),
            # Completion: one over limit
            (_completion_request, 10, 50, 59, False),
        ],
        ids=[
            "chat-under",
            "chat-exact",
            "chat-over",
            "completion-under",
            "completion-exact",
            "completion-over",
        ],
    )
    def test_boundary(self, request_factory, content_tokens, max_tokens, limit, expected_valid):
        content = " ".join(["word"] * content_tokens)
        req = request_factory(content, max_tokens)
        is_valid, error_message = validate_tokens_limit(req, max_tokens_allowed=limit)
        assert is_valid is expected_valid
        if not expected_valid:
            assert "exceeds maximum token limit" in error_message.lower()

    def test_chat_default_max_tokens(self):
        """When max_tokens is not set, the default (1024) is used."""
        req = OpenAIChatCompletionRequest(
            messages=[{"role": "user", "content": "hello"}],
        )
        # 1 word + 4 overhead + 1024 default = 1029
        is_valid, _ = validate_tokens_limit(req, max_tokens_allowed=1029)
        assert is_valid is True
        is_valid, _ = validate_tokens_limit(req, max_tokens_allowed=1028)
        assert is_valid is False

    def test_completion_default_max_tokens(self):
        """When max_tokens is not set, the default (1024) is used."""
        req = OpenAICompletionRequest(prompt="hello")
        # 1 word + 1024 default = 1025
        is_valid, _ = validate_tokens_limit(req, max_tokens_allowed=1025)
        assert is_valid is True
        is_valid, _ = validate_tokens_limit(req, max_tokens_allowed=1024)
        assert is_valid is False

    def test_error_message_contains_token_counts(self):
        req = _chat_request("one two three", max_tokens=100)
        is_valid, msg = validate_tokens_limit(req, max_tokens_allowed=10)
        assert is_valid is False
        # 3 content tokens + 4 overhead = 7 message tokens
        assert "7" in msg  # message tokens (content + overhead)
        assert "100" in msg  # requested tokens
        assert "10" in msg  # max allowed

    def test_counts_the_tool_definitions(self):
        """The client's tool definitions are forwarded to the provider, which renders them into the prompt."""
        tool = {"type": "function", "function": {"name": "lookup", "description": "word " * 100}}
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}], max_tokens=100)
        assert validate_tokens_limit(req, max_tokens_allowed=105)[0] is True

        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}], max_tokens=100, tools=[tool])
        is_valid, msg = validate_tokens_limit(req, max_tokens_allowed=200)
        assert is_valid is False
        assert "Tool definitions:" in msg

    def test_counts_the_tool_call_history(self):
        call = {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "word " * 100}}
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "c1", "content": "result"},
            {"role": "user", "content": "and?"},
        ]
        req = OpenAIChatCompletionRequest(messages=messages, max_tokens=100)
        assert validate_tokens_limit(req, max_tokens_allowed=200)[0] is False

    @pytest.mark.parametrize("request_factory", [_chat_request, _completion_request])
    @pytest.mark.parametrize("failure_stage", ["initialization", "invocation"])
    def test_counter_failure_stops_validation(self, request_factory, failure_stage):
        from api.dependencies.token_budget import logger

        failure = RuntimeError("private request content and credentials")
        counter = patch("api.dependencies.token_budget.get_num_tokens", side_effect=failure)
        if failure_stage == "invocation":

            def fail_counting(_text):
                raise failure

            counter = patch("api.dependencies.token_budget.get_num_tokens", return_value=fail_counting)

        records = []
        sink = logger.add(lambda message: records.append(message.record))
        try:
            with counter, pytest.raises(ServiceUnavailableError) as error:
                validate_tokens_limit(request_factory("hello", max_tokens=100), max_tokens_allowed=200)
        finally:
            logger.remove(sink)

        assert error.value.code == "TOKEN_VALIDATION_UNAVAILABLE"
        assert error.value.status_code == 503
        assert "Unable to validate request token limit" in error.value.message
        assert "Try again" in error.value.message
        assert "private" not in str(error.value)
        assert error.value.__cause__ is failure
        diagnostic = next(record for record in records if record["extra"].get("error_type") == "RuntimeError")
        assert diagnostic["extra"]["traceback"]
        assert "private" not in repr(diagnostic)

    @pytest.mark.parametrize("function", ["_runtime_config", "effective_max_output_tokens", "message_tokens"])
    def test_unrelated_failure_is_not_reported_as_counter_unavailability(self, function):
        failure = RuntimeError("unrelated programming or configuration error")
        with (
            patch(f"api.dependencies.token_budget.{function}", side_effect=failure),
            pytest.raises(RuntimeError) as error,
        ):
            validate_tokens_limit(_chat_request("hello"), max_tokens_allowed=2000)
        assert error.value is failure

    def test_serialization_failure_is_not_reported_as_counter_unavailability(self):
        failure = RuntimeError("serialization failure")
        with patch.object(OpenAIChatCompletionRequest, "model_dump", side_effect=failure):
            with pytest.raises(RuntimeError) as error:
                validate_tokens_limit(_chat_request("hello"), max_tokens_allowed=2000)
        assert error.value is failure


class TestOnlySentHistoryCounts:
    """A conversation is checked on what the model is sent: the pinned system
    prompt and the last ``chat_history_depth`` messages, not what is cut."""

    @staticmethod
    def _conversation(turns: int, system: bool = False) -> OpenAIChatCompletionRequest:
        messages = [{"role": "system", "content": "pinned " * 10}] if system else []
        for i in range(turns):
            messages.append({"role": "user" if i % 2 == 0 else "assistant", "content": "word " * 50})
        return OpenAIChatCompletionRequest(messages=messages, max_tokens=100)

    def test_a_long_conversation_is_checked_on_its_window(self):
        from core.config.root import Settings

        s = Settings(rag={"chat_history_depth": 4})
        # 4 messages of 50 words + 4 overhead each + 100 output = 316; all 9 would be 586.
        req = self._conversation(9)
        assert validate_tokens_limit(req, max_tokens_allowed=316, settings=s)[0] is True
        assert validate_tokens_limit(req, max_tokens_allowed=315, settings=s)[0] is False

    def test_the_pinned_system_prompt_still_counts(self):
        from core.config.root import Settings

        s = Settings(rag={"chat_history_depth": 4})
        # + the system prompt: 10 words + 4 overhead.
        req = self._conversation(9, system=True)
        assert validate_tokens_limit(req, max_tokens_allowed=330, settings=s)[0] is True
        assert validate_tokens_limit(req, max_tokens_allowed=329, settings=s)[0] is False

    def test_a_partition_depth_widens_the_window(self):
        from core.config.root import Settings

        s = Settings(rag={"chat_history_depth": 4})
        s.partitions["deep"] = SimpleNamespace(chat_history_depth=6, chat_llm=None)
        req = self._conversation(9)
        # 6 messages: 6 * 54 + 100 = 424.
        assert validate_tokens_limit(req, max_tokens_allowed=424, settings=s, partitions=["deep"])[0] is True
        assert validate_tokens_limit(req, max_tokens_allowed=423, settings=s, partitions=["deep"])[0] is False


# ---------------------------------------------------------------------------
# Per-endpoint token budgets (admin-configurable, default-endpoint sourced)
# ---------------------------------------------------------------------------


def _settings_with_default_llm(**extra):
    """Fresh Settings whose default LLM endpoint carries the given extra keys."""
    from core.config.model_endpoints import ModelEndpointConfig
    from core.config.root import Settings

    s = Settings()
    s.models.llm["default"] = ModelEndpointConfig(endpoint="http://llm:8000/v1", extra=dict(extra))
    return s


class TestEndpointConfiguredOutputTokens:
    """validate_tokens_limit uses the default LLM endpoint's max_output_tokens
    as the fallback when the request doesn't set max_tokens."""

    def test_uses_endpoint_output_tokens_default(self):
        from core.config.model_endpoints import LLM_OUTPUT_TOKENS_KEY

        s = _settings_with_default_llm(**{LLM_OUTPUT_TOKENS_KEY: 2048})
        # Explicit None bypasses the schema default_factory so the fallback runs.
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}], max_tokens=None)
        # 1 word + 4 overhead + 2048 endpoint default = 2053
        assert validate_tokens_limit(req, max_tokens_allowed=2053, settings=s)[0] is True
        assert validate_tokens_limit(req, max_tokens_allowed=2052, settings=s)[0] is False

    def test_falls_back_to_global_when_endpoint_has_no_override(self):
        s = _settings_with_default_llm()  # no override → global default (1024)
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}], max_tokens=None)
        # 1 + 4 + 1024 global default = 1029
        assert validate_tokens_limit(req, max_tokens_allowed=1029, settings=s)[0] is True
        assert validate_tokens_limit(req, max_tokens_allowed=1028, settings=s)[0] is False


class TestGetMaxModelTokens:
    """get_max_model_tokens precedence: endpoint config > startup-primed > global."""

    def test_endpoint_config_wins_over_primed(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        import api.dependencies.token_budget as token_budget
        from core.config.model_endpoints import LLM_CONTEXT_SIZE_KEY

        s = _settings_with_default_llm(**{LLM_CONTEXT_SIZE_KEY: 32768})
        monkeypatch.setattr(model_limits, "load_config", lambda: s)
        monkeypatch.setattr(token_budget, "load_config", lambda: s)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {"default": 8000})  # auto-probed value present
        assert model_limits.get_max_model_tokens() == 32768

    def test_primed_used_when_no_endpoint_config(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        import api.dependencies.token_budget as token_budget

        s = _settings_with_default_llm()  # no override
        monkeypatch.setattr(model_limits, "load_config", lambda: s)
        monkeypatch.setattr(token_budget, "load_config", lambda: s)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {"default": 8000})
        assert model_limits.get_max_model_tokens() == 8000

    def test_global_fallback_when_nothing_configured(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        import api.dependencies.token_budget as token_budget

        s = _settings_with_default_llm()  # no override
        monkeypatch.setattr(model_limits, "load_config", lambda: s)
        monkeypatch.setattr(token_budget, "load_config", lambda: s)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})
        assert model_limits.get_max_model_tokens() == int(s.llm_context.max_llm_context_size)


class _FakeOpenAIModel:
    """Minimal stand-in for the openai SDK's Model object — needs .id and
    either .model_dump() or .dict() reporting max_model_len."""

    def __init__(self, id: str, max_model_len: int):
        self.id = id
        self._max_model_len = max_model_len

    def model_dump(self):
        return {"id": self.id, "max_model_len": self._max_model_len}


async def test_fetch_max_model_tokens_reads_vendor_extra_from_real_sdk_model(monkeypatch):
    """`max_model_len` is a vLLM vendor extension on the OpenAI /v1/models entry.

    Uses the *real* SDK ``Model`` rather than a stand-in, because the shape is
    the whole point: pydantic dumps extras at the top level, so a top-level
    lookup is the only one that can match. The helper previously also consulted
    ``model_data["model_extra"]`` — `model_extra` is an instance property, never
    a key in the dump, so that branch was unreachable. This pins the live path
    against the shape the SDK actually produces.
    """
    import api.dependencies.model_limits as model_limits
    from openai.types import Model

    sdk_model = Model.construct(id="model-a", created=0, object="model", owned_by="vllm", max_model_len=8192)
    assert "model_extra" not in sdk_model.model_dump()  # the removed branch could never fire

    async def fake_get_openai_models(*, base_url, api_key):
        return [sdk_model]

    monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)

    got = await model_limits._fetch_max_model_tokens(base_url="http://default:8000/v1", model_id="model-a", api_key="k")
    assert got == 8192


class TestPrimeMaxModelTokens:
    """prime_max_model_tokens probes every registered LLM endpoint's
    /v1/models for max_model_len — not just the default — caching per
    endpoint name so a partition's chat_llm preset gets its own auto-probed
    budget (the '639' fix)."""

    async def test_probes_each_distinct_endpoint_and_caches_by_name(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="model-a")
        s.models.llm["mistral"] = ModelEndpointConfig(endpoint="http://mistral:8000/v1", model_name="model-b")
        calls = []

        async def fake_get_openai_models(base_url, api_key, timeout=30):
            calls.append(base_url)
            return {
                "http://default:8000/v1": [_FakeOpenAIModel("model-a", 8192)],
                "http://mistral:8000/v1": [_FakeOpenAIModel("model-b", 32768)],
            }[base_url]

        monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        await model_limits.prime_max_model_tokens(s)

        assert model_limits._max_model_tokens_by_name == {"default": 8192, "mistral": 32768}
        assert sorted(calls) == ["http://default:8000/v1", "http://mistral:8000/v1"]

    async def test_dedupes_aliased_default_endpoint(self, monkeypatch):
        """The "default" name always aliases whichever endpoint is is_default
        (same ModelEndpointConfig object) — it must be probed once, and the
        result cached under both names."""
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        shared = ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="model-a")
        s.models.llm["default"] = shared
        s.models.llm["model-a"] = shared
        calls = []

        async def fake_get_openai_models(base_url, api_key, timeout=30):
            calls.append(base_url)
            return [_FakeOpenAIModel("model-a", 8192)]

        monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        await model_limits.prime_max_model_tokens(s)

        assert model_limits._max_model_tokens_by_name == {"default": 8192, "model-a": 8192}
        assert calls == ["http://default:8000/v1"]

    async def test_endpoint_without_model_name_is_skipped(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(endpoint="http://default:8000/v1")  # no model_name

        async def fake_get_openai_models(base_url, api_key, timeout=30):
            pytest.fail("must not probe an endpoint with no model_name")

        monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        await model_limits.prime_max_model_tokens(s)

        assert model_limits._max_model_tokens_by_name == {}

    async def test_one_endpoint_probe_failure_does_not_affect_others(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="model-a")
        s.models.llm["broken"] = ModelEndpointConfig(endpoint="http://broken:8000/v1", model_name="model-b")

        async def fake_get_openai_models(base_url, api_key, timeout=30):
            if base_url == "http://broken:8000/v1":
                raise RuntimeError("connection refused")
            return [_FakeOpenAIModel("model-a", 8192)]

        monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        await model_limits.prime_max_model_tokens(s)

        assert model_limits._max_model_tokens_by_name == {"default": 8192}

    async def test_concurrent_refreshes_are_serialized(self, monkeypatch):
        """Overlapping refreshes (e.g. several endpoint writes in quick
        succession) run one at a time under the lock, so a slower, older probe
        can't finish last and overwrite a newer refresh's cache."""
        import asyncio

        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="model-a")

        in_flight = 0
        max_in_flight = 0

        async def fake_get_openai_models(base_url, api_key, timeout=30):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0)  # yield: a second, unserialized refresh would interleave here
            in_flight -= 1
            return [_FakeOpenAIModel("model-a", 8192)]

        monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        await asyncio.gather(model_limits.prime_max_model_tokens(s), model_limits.prime_max_model_tokens(s))

        assert max_in_flight == 1  # the lock prevents overlapping probes
        assert model_limits._max_model_tokens_by_name == {"default": 8192}

    async def test_probe_uses_the_endpoints_configured_timeout(self, monkeypatch):
        """Each probe is bounded by that endpoint's own timeout.

        Probes run serially under the lock, so an endpoint falling back to the
        helper's generic default would hold every later refresh for longer than
        the admin asked for — widening the window in which the cache is empty.
        """
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(
            endpoint="http://default:8000/v1", model_name="model-a", timeout=7.5
        )
        seen: list[float] = []

        async def fake_get_openai_models(base_url, api_key, timeout=30):
            seen.append(timeout)
            return [_FakeOpenAIModel("model-a", 8192)]

        monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        await model_limits.prime_max_model_tokens(s)

        assert seen == [7.5]


class TestInvalidateMaxModelTokens:
    """A model-endpoint write swaps config.models.llm synchronously but
    re-probes /v1/models in a background task. Invalidating inline keeps that
    window falling back to the global default rather than serving another
    endpoint's probed limit."""

    def test_clears_the_probed_cache(self, monkeypatch):
        import api.dependencies.model_limits as model_limits

        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {"default": 8192})

        model_limits.invalidate_max_model_tokens()

        assert model_limits._max_model_tokens_by_name == {}

    def test_cleared_cache_falls_back_to_the_global_default(self, monkeypatch):
        """The window degrades to the conservative global value, not to another
        endpoint's probed limit."""
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="model-a")
        # Probed value deliberately unlike the global fallback, so the assertion
        # below can only pass by actually falling through to the global tier.
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {"default": 128000})

        assert model_limits.get_max_model_tokens(settings=s) == 128000  # probed value while fresh

        model_limits.invalidate_max_model_tokens()

        assert model_limits.get_max_model_tokens(settings=s) == int(s.llm_context.max_llm_context_size)

    async def test_refresh_invalidated_mid_probe_discards_its_results(self, monkeypatch):
        """An in-flight probe must not republish over a later invalidation.

        The probe snapshots the registry before awaiting; if a write lands while
        it is in flight, its results describe a registry that no longer exists.
        Publishing them would silently re-open the stale window the write's own
        invalidation just closed.
        """
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="model-a")

        async def fake_get_openai_models(base_url, api_key, timeout=30):
            # A model-endpoint write lands while this probe is in flight.
            model_limits.invalidate_max_model_tokens()
            return [_FakeOpenAIModel("model-a", 8192)]

        monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        await model_limits.prime_max_model_tokens(s)

        assert model_limits._max_model_tokens_by_name == {}  # discarded, not published
        # The write's own refresh is still to come, so the detection stays pending.
        assert model_limits.max_model_tokens_probe_pending() is True

    async def test_uninvalidated_refresh_still_publishes(self, monkeypatch):
        """The generation guard must not block the normal path."""
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="model-a")

        async def fake_get_openai_models(base_url, api_key, timeout=30):
            return [_FakeOpenAIModel("model-a", 8192)]

        monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        await model_limits.prime_max_model_tokens(s)

        assert model_limits._max_model_tokens_by_name == {"default": 8192}


class TestProbePending:
    """The admin UI shows "detecting" rather than the global fallback while an
    endpoint write's re-probe is in flight: an empty cache entry then means
    "not probed yet", not "the endpoint reports no max_model_len"."""

    def test_not_pending_before_any_write(self):
        import api.dependencies.model_limits as model_limits

        assert model_limits.max_model_tokens_probe_pending() is False

    async def test_pending_from_invalidation_until_the_refresh_publishes(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="model-a")

        async def fake_get_openai_models(base_url, api_key, timeout=30):
            return [_FakeOpenAIModel("model-a", 131072)]

        monkeypatch.setattr(model_limits, "get_openai_models", fake_get_openai_models)
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {"default": 131072})

        model_limits.invalidate_max_model_tokens()
        assert model_limits.max_model_tokens_probe_pending() is True
        assert model_limits.probed_max_model_tokens("default") is None

        await model_limits.prime_max_model_tokens(s)
        assert model_limits.max_model_tokens_probe_pending() is False
        assert model_limits.probed_max_model_tokens("default") == 131072

    async def test_a_failed_refresh_stops_the_detection(self, monkeypatch):
        """Requests fall back to the global window after a failed refresh, so
        the admin UI must show that rather than poll "detecting" forever."""
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig
        from core.config.root import Settings

        s = Settings()
        s.models.llm["default"] = ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="model-a")

        async def broken_fetch(**kwargs):
            raise RuntimeError("probe blew up")

        monkeypatch.setattr(model_limits, "_fetch_max_model_tokens", broken_fetch)
        model_limits.invalidate_max_model_tokens()

        with pytest.raises(RuntimeError):
            await model_limits.prime_max_model_tokens(s)

        assert model_limits.max_model_tokens_probe_pending() is False
        assert model_limits.probed_max_model_tokens("default") is None


class TestMaxPromptTokens:
    """What the router hands ChatService to cap the retrieved sources: the
    answering endpoint's window minus the output budget."""

    def test_window_minus_output_budget(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        import api.dependencies.token_budget as token_budget
        from core.config.model_endpoints import LLM_CONTEXT_SIZE_KEY

        s = _settings_with_default_llm(**{LLM_CONTEXT_SIZE_KEY: 16384})
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}], max_tokens=2048)
        assert token_budget.max_prompt_tokens_for(req, s, None) == 16384 - 2048

    def test_probed_window_when_the_endpoint_sets_none(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        import api.dependencies.token_budget as token_budget

        s = _settings_with_default_llm()
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {"default": 131072})
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}])
        token_budget.apply_default_max_tokens(req, s, None)
        assert token_budget.max_prompt_tokens_for(req, s, None) == 131072 - s.llm_context.max_output_tokens

    def test_global_fallback_window_when_nothing_is_known(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        import api.dependencies.token_budget as token_budget

        s = _settings_with_default_llm()
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}])
        token_budget.apply_default_max_tokens(req, s, None)
        assert token_budget.max_prompt_tokens_for(req, s, None) == (
            s.llm_context.max_llm_context_size - s.llm_context.max_output_tokens
        )

    def test_client_supplied_endpoint_has_no_known_window(self, monkeypatch):
        import api.dependencies.token_budget as token_budget
        from core.config.endpoints import LLM_OVERRIDE_ENDPOINT_ENV

        monkeypatch.setenv(LLM_OVERRIDE_ENDPOINT_ENV, "true")
        s = _settings_with_default_llm()
        req = OpenAIChatCompletionRequest(
            messages=[{"role": "user", "content": "hello"}],
            metadata={"llm_override": {"base_url": "https://api.example.com/v1", "model": "m"}},
        )
        assert token_budget.max_prompt_tokens_for(req, s, None) is None


def _partition_config(chat_llm=None):
    from core.config.indexation_pipeline import IndexationPipelineConfig
    from core.config.retrieval_pipeline import RetrievalPipelineConfig
    from core.models.preset import PartitionConfig

    return PartitionConfig(
        name="p",
        indexation=IndexationPipelineConfig(),
        retrieval=RetrievalPipelineConfig(),
        chat_llm=chat_llm,
    )


class TestPartitionResolvedMaxModelTokens:
    """get_max_model_tokens resolves the partition's chat_llm preset endpoint
    over the default when the request is scoped to a partition that sets one —
    the '639' fix: checking against the LLM that will actually answer, not
    always the global default."""

    def test_partition_preset_endpoint_budget_wins_over_default(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import LLM_CONTEXT_SIZE_KEY, LLM_OUTPUT_TOKENS_KEY, ModelEndpointConfig

        s = _settings_with_default_llm(**{LLM_CONTEXT_SIZE_KEY: 8192})
        s.models.llm["mistral"] = ModelEndpointConfig(
            endpoint="http://mistral:8000/v1",
            extra={LLM_CONTEXT_SIZE_KEY: 32768, LLM_OUTPUT_TOKENS_KEY: 4096},
        )
        s.partitions["p"] = _partition_config(chat_llm="mistral")
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {"default": 8000, "mistral": 16000})

        assert model_limits.get_max_model_tokens(partitions=["p"], settings=s) == 32768
        # No partition (direct-LLM) still resolves the default endpoint.
        assert model_limits.get_max_model_tokens(partitions=None, settings=s) == 8192

    def test_partition_preset_uses_its_own_probed_value(self, monkeypatch):
        """Each endpoint's auto-probed max_model_len is cached under its own
        name (prime_max_model_tokens probes every registered LLM endpoint,
        not just the default) — a partition preset with no admin override
        gets its own probed budget, not the default endpoint's."""
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig

        s = _settings_with_default_llm()  # no explicit context size configured
        s.models.llm["mistral"] = ModelEndpointConfig(endpoint="http://mistral:8000/v1")
        s.partitions["p"] = _partition_config(chat_llm="mistral")
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {"default": 8000, "mistral": 32768})

        assert model_limits.get_max_model_tokens(partitions=["p"], settings=s) == 32768
        assert model_limits.get_max_model_tokens(partitions=None, settings=s) == 8000

    def test_unprobed_preset_falls_back_to_global_not_default_probed_value(self, monkeypatch):
        """A resolved endpoint with neither an admin override nor a
        successful probe of its own must not silently borrow the default
        endpoint's cached probe — it falls straight to the global default."""
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import ModelEndpointConfig

        s = _settings_with_default_llm()  # no explicit context size configured
        s.models.llm["mistral"] = ModelEndpointConfig(endpoint="http://mistral:8000/v1")
        s.partitions["p"] = _partition_config(chat_llm="mistral")
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {"default": 8000})  # "mistral" never probed

        assert model_limits.get_max_model_tokens(partitions=["p"], settings=s) == int(
            s.llm_context.max_llm_context_size
        )
        assert model_limits.get_max_model_tokens(partitions=None, settings=s) == 8000

    def test_conflicting_partition_presets_fall_back_to_default(self, monkeypatch):
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import LLM_CONTEXT_SIZE_KEY, ModelEndpointConfig

        s = _settings_with_default_llm(**{LLM_CONTEXT_SIZE_KEY: 8192})
        s.models.llm["mistral"] = ModelEndpointConfig(
            endpoint="http://mistral:8000/v1", extra={LLM_CONTEXT_SIZE_KEY: 32768}
        )
        s.models.llm["llama"] = ModelEndpointConfig(endpoint="http://llama:8000/v1", extra={LLM_CONTEXT_SIZE_KEY: 4096})
        s.partitions["a"] = _partition_config(chat_llm="mistral")
        s.partitions["b"] = _partition_config(chat_llm="llama")
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        assert model_limits.get_max_model_tokens(partitions=["a", "b"], settings=s) == 8192

    def test_stale_partition_preset_falls_back_to_default_endpoint_budget(self, monkeypatch):
        """A partition ``chat_llm`` naming an endpoint that was later deleted or
        renamed (nothing cascades the preset) must resolve the preflight to the
        catalog default — mirroring ``ChatService._resolve_llm``'s KeyError
        fallback — so the budget matches the endpoint that actually answers.

        Otherwise the preflight would fall to the *global* budget while the
        default endpoint (potentially smaller) answers, letting an oversized
        request clear the 413 guard and then exceed the real window."""
        import api.dependencies.model_limits as model_limits
        from core.config.model_endpoints import LLM_CONTEXT_SIZE_KEY

        # Default endpoint configured smaller (4096) than the global fallback (8192).
        s = _settings_with_default_llm(**{LLM_CONTEXT_SIZE_KEY: 4096})
        s.partitions["p"] = _partition_config(chat_llm="ghost")  # "ghost" is not in the catalog
        monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})

        assert s.llm_context.max_llm_context_size == 8192  # global is larger — the bug returned this
        # Resolves to the default endpoint's 4096 (what answers), not the global 8192.
        assert model_limits.get_max_model_tokens(partitions=["p"], settings=s) == 4096


class TestApplyDefaultMaxTokens:
    """An omitted ``max_tokens`` is resolved against the endpoint that actually
    answers, *after* the partition is known — not baked in at body-parse time
    from the default endpoint (which would cap a partition whose own chat_llm
    endpoint allows more, and send that wrong cap downstream)."""

    def test_schema_leaves_max_tokens_unset(self):
        """The schema must not pre-fill it — that is what defeated the
        partition-aware fallback."""
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}])
        assert req.max_tokens is None

    def test_partition_preset_output_budget_wins_over_default(self):
        import api.dependencies.token_budget as token_budget
        from core.config.model_endpoints import LLM_OUTPUT_TOKENS_KEY, ModelEndpointConfig

        s = _settings_with_default_llm(**{LLM_OUTPUT_TOKENS_KEY: 1024})
        s.models.llm["mistral"] = ModelEndpointConfig(
            endpoint="http://mistral:8000/v1", extra={LLM_OUTPUT_TOKENS_KEY: 4096}
        )
        s.partitions["p"] = _partition_config(chat_llm="mistral")

        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}])
        token_budget.apply_default_max_tokens(req, s, ["p"])
        # The answering endpoint allows 4096 — not the default endpoint's 1024.
        assert req.max_tokens == 4096

    def test_no_partition_uses_default_endpoint_budget(self):
        import api.dependencies.token_budget as token_budget
        from core.config.model_endpoints import LLM_OUTPUT_TOKENS_KEY

        s = _settings_with_default_llm(**{LLM_OUTPUT_TOKENS_KEY: 1024})
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}])
        token_budget.apply_default_max_tokens(req, s, None)
        assert req.max_tokens == 1024

    def test_global_fallback_when_endpoint_has_no_override(self):
        import api.dependencies.token_budget as token_budget

        s = _settings_with_default_llm()  # no per-endpoint override
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}])
        token_budget.apply_default_max_tokens(req, s, None)
        assert req.max_tokens == s.llm_context.max_output_tokens

    def test_explicit_client_value_is_honoured(self):
        """A caller-supplied max_tokens is never overwritten."""
        import api.dependencies.token_budget as token_budget
        from core.config.model_endpoints import LLM_OUTPUT_TOKENS_KEY

        s = _settings_with_default_llm(**{LLM_OUTPUT_TOKENS_KEY: 4096})
        req = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hello"}], max_tokens=7)
        token_budget.apply_default_max_tokens(req, s, None)
        assert req.max_tokens == 7

    @pytest.mark.parametrize("llm_override", ["gpt-5.1", ["gpt-5.1"], 7])
    def test_non_mapping_llm_override_falls_back_to_the_server_default(self, llm_override):
        """``metadata`` is validated only as ``dict[str, Any]``, so this reaches the
        read; ``.get`` on it would raise ``AttributeError`` — a 500."""
        import api.dependencies.token_budget as token_budget
        from core.config.model_endpoints import LLM_OUTPUT_TOKENS_KEY

        s = _settings_with_default_llm(**{LLM_OUTPUT_TOKENS_KEY: 1024})
        req = OpenAIChatCompletionRequest(
            messages=[{"role": "user", "content": "hello"}],
            metadata={"llm_override": llm_override},
        )
        token_budget.apply_default_max_tokens(req, s, None)
        assert req.max_tokens == 1024
