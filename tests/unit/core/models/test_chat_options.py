"""What a chat request asks for, read once from its metadata."""

import pytest
from core.models.chat import (
    AGENTIC_STREAM_REFUSAL,
    ChatOptions,
    RagMode,
    RetrievalOverrides,
    check_agentic_request,
    parse_rag_mode,
)
from core.utils.exceptions import ValidationError


def test_empty_metadata_gives_the_defaults():
    assert ChatOptions.from_metadata(None) == ChatOptions()
    assert ChatOptions.from_metadata({}) == ChatOptions()


@pytest.mark.parametrize(
    "key",
    [
        "require_retrieval",
        "bypass_query_contextualization",
        "include_retrieval_trace",
        "compare_original_query",
        "include_all_retrieved_sources",
    ],
)
def test_diagnostic_and_retrieval_flags_count_only_json_true(key):
    assert getattr(ChatOptions.from_metadata({key: True}), key) is True
    for value in ("true", 1, "yes"):
        assert getattr(ChatOptions.from_metadata({key: value}), key) is False


@pytest.mark.parametrize("key", ["websearch", "use_map_reduce", "spoken_style_answer"])
def test_source_and_answer_flags_accept_any_truthy_value(key):
    assert getattr(ChatOptions.from_metadata({key: "yes"}), key) is True
    assert getattr(ChatOptions.from_metadata({key: 0}), key) is False


def test_attachments_keep_only_well_formed_ids():
    options = ChatOptions.from_metadata(
        {"attachments": [{"id": "f1"}, {"id": ""}, {"id": 3}, "f2", {"name": "x"}, {"id": "f1"}]}
    )
    assert options.attachment_ids == ("f1", "f1")
    assert options.attachments_sent is True


def test_attachments_that_are_not_a_list_are_ignored_but_still_reported_as_sent():
    options = ChatOptions.from_metadata({"attachments": {"id": "f1"}})
    assert options.attachment_ids == ()
    assert options.attachments_sent is True


def test_retrieval_overrides_list_only_what_the_request_changes():
    overrides = RetrievalOverrides.from_metadata(
        {"retrieval_top_k": 5, "retrieval_similarity_threshold": 1, "retrieval_disable_reranker": True}
    )
    assert overrides.as_options() == {"top_k": 5, "similarity_threshold": 1.0, "disable_reranker": True}
    assert RetrievalOverrides.from_metadata({"retrieval_disable_expansion": "true"}).as_options() == {}


@pytest.mark.parametrize("threshold", ["abc", [1], {"a": 1}, 10**400])
def test_a_threshold_that_is_not_a_number_is_no_override(threshold):
    """Text completions don't validate their metadata: such a value is ignored there, never a 500."""
    options = ChatOptions.from_metadata({"retrieval_similarity_threshold": threshold})
    assert options.retrieval.similarity_threshold is None
    assert options.retrieval.as_options() == {}


@pytest.mark.parametrize(
    ("metadata", "mode"),
    [
        ({}, "contextualized"),
        ({"bypass_query_contextualization": True}, "original"),
        ({"compare_original_query": True}, "compare"),
        ({"compare_original_query": True, "bypass_query_contextualization": True}, "compare"),
    ],
)
def test_query_mode(metadata, mode):
    assert ChatOptions.from_metadata(metadata).query_mode == mode


@pytest.mark.parametrize(
    ("value", "mode"), [(None, RagMode.CLASSIC), ("classic", RagMode.CLASSIC), ("agentic", RagMode.AGENTIC)]
)
def test_the_rag_mode_is_classic_unless_agentic_is_named(value, mode):
    assert parse_rag_mode(value) is mode
    assert ChatOptions.from_metadata({"rag_mode": value} if value else {}).rag_mode is mode


@pytest.mark.parametrize("value", ["simple", "AGENTIC", "", 1])
def test_an_unknown_rag_mode_never_falls_back_to_another(value):
    with pytest.raises(ValueError, match="rag_mode must be one of: classic, agentic"):
        parse_rag_mode(value)
    with pytest.raises(ValidationError) as error:
        ChatOptions.from_metadata({"rag_mode": value})
    assert error.value.status_code == 422


def test_the_agent_profile_is_read_as_sent():
    assert ChatOptions.from_metadata({"rag_mode": "agentic", "agent_profile": "legal"}).agent_profile == "legal"
    assert ChatOptions.from_metadata({"rag_mode": "agentic"}).agent_profile is None


def _check(metadata, *, stream=False, client_tools=False, structured_output=False):
    check_agentic_request(metadata, stream=stream, client_tools=client_tools, structured_output=structured_output)


def test_a_request_in_another_mode_is_not_checked():
    everything = {
        "websearch": True,
        "use_map_reduce": True,
        "spoken_style_answer": True,
        "include_retrieval_trace": True,
        "compare_original_query": True,
        "retrieval_top_k": 5,
        "agent_profile": 3,
    }
    _check(everything, stream=True, client_tools=True, structured_output=True)
    _check({**everything, "rag_mode": "classic"}, stream=True, client_tools=True, structured_output=True)


def test_a_plain_agentic_request_passes():
    _check({"rag_mode": "agentic", "agent_profile": "legal", "websearch": False, "include_retrieval_trace": False})


@pytest.mark.parametrize(
    ("metadata", "flags", "message"),
    [
        ({}, {"stream": True}, AGENTIC_STREAM_REFUSAL),
        ({"include_retrieval_trace": True}, {}, "drop include_retrieval_trace"),
        ({}, {"client_tools": True}, "runs its own tools"),
        ({"websearch": "yes"}, {}, "drop websearch"),
        ({"use_map_reduce": 1}, {}, "drop use_map_reduce"),
        ({}, {"structured_output": True}, "drop response_format"),
        ({"spoken_style_answer": True}, {}, "drop spoken_style_answer"),
        (
            {"compare_original_query": True, "bypass_query_contextualization": True},
            {},
            "drop compare_original_query and bypass_query_contextualization",
        ),
        (
            {"retrieval_top_k": 5, "retrieval_disable_reranker": True},
            {},
            "drop retrieval_top_k, retrieval_disable_reranker",
        ),
        ({"agent_profile": ["legal"]}, {}, "agent_profile must be a string"),
    ],
)
def test_an_agentic_request_is_told_what_to_drop(metadata, flags, message):
    with pytest.raises(ValueError) as error:
        _check({"rag_mode": "agentic", **metadata}, **flags)

    assert message in str(error.value)
