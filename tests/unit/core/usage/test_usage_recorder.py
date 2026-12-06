"""What a model call records, and what it must never do while recording.

The recorder sits inside every client, so two properties matter beyond the
numbers: it records nothing when nobody is to be charged (no context), and it
never fails the call it measures.
"""

from __future__ import annotations

import pytest
from core.usage import (
    Quantity,
    StreamUsage,
    UsageContext,
    bind_usage_context,
    install_usage_sink,
    is_recording,
    record_audio_seconds,
    record_pages,
    record_response_usage,
    remove_usage_sink,
)


class ListSink:
    def __init__(self) -> None:
        self.added: list[tuple[UsageContext, Quantity]] = []

    def add(self, context: UsageContext, quantity: Quantity) -> None:
        self.added.append((context, quantity))


@pytest.fixture
def sink():
    sink = ListSink()
    install_usage_sink(sink)
    yield sink
    install_usage_sink(None)


QUESTION = UsageContext(user_id=3, operation="question", partition="p", end_user="instance:alice.twake.app")
INDEXING = UsageContext(user_id=3, operation="indexing", partition="p", end_user="partition:p")


def quantities(sink: ListSink) -> list[Quantity]:
    return [quantity for _, quantity in sink.added]


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def test_the_usage_block_of_a_response_is_recorded_for_the_current_context(sink):
    response = {"model": "mistral-small", "usage": {"prompt_tokens": 5400, "completion_tokens": 620}}

    with bind_usage_context(QUESTION):
        record_response_usage(response, model="configured-name")

    assert sink.added == [(QUESTION, Quantity(model="mistral-small", input_tokens=5400, output_tokens=620))]


def test_cached_and_reasoning_tokens_are_recorded_when_the_response_gives_them(sink):
    response = {
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "prompt_tokens_details": {"cached_tokens": 64},
            "completion_tokens_details": {"reasoning_tokens": 25},
        }
    }

    with bind_usage_context(QUESTION):
        record_response_usage(response, model="m")

    assert quantities(sink) == [
        Quantity(model="m", input_tokens=100, output_tokens=40, cached_input_tokens=64, reasoning_tokens=25)
    ]


def test_an_embedding_response_counts_input_tokens_only(sink):
    response = {"data": [], "usage": {"prompt_tokens": 12, "total_tokens": 12}}

    with bind_usage_context(INDEXING):
        record_response_usage(response, model="bge-m3")

    assert quantities(sink) == [Quantity(model="bge-m3", input_tokens=12)]


def test_a_response_that_reports_only_a_total_counts_it_as_input(sink):
    # Rerank servers report one number: they read text and write none.
    with bind_usage_context(INDEXING):
        record_response_usage({"usage": {"total_tokens": 321}}, model="reranker")

    assert quantities(sink) == [Quantity(model="reranker", input_tokens=321)]


def test_the_total_is_not_used_when_the_response_splits_its_tokens(sink):
    with bind_usage_context(QUESTION):
        record_response_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}, model="m")

    assert quantities(sink) == [Quantity(model="m", input_tokens=10, output_tokens=5)]


def test_the_input_output_spelling_of_the_usage_block_is_read_too(sink):
    with bind_usage_context(QUESTION):
        record_response_usage({"usage": {"input_tokens": 7, "output_tokens": 3}}, model="m")

    assert quantities(sink) == [Quantity(model="m", input_tokens=7, output_tokens=3)]


def test_the_model_that_was_sent_stands_in_when_the_response_names_none(sink):
    with bind_usage_context(QUESTION):
        record_response_usage({"usage": {"prompt_tokens": 1, "completion_tokens": 1}}, model="sent-name")
        record_response_usage({"model": "", "usage": {"prompt_tokens": 1, "completion_tokens": 1}}, model="sent-name")
        record_response_usage({"usage": {"prompt_tokens": 1, "completion_tokens": 1}}, model=None)

    assert [quantity.model for quantity in quantities(sink)] == ["sent-name", "sent-name", "unknown"]


def test_nothing_is_recorded_without_a_context(sink):
    record_response_usage({"usage": {"prompt_tokens": 5, "completion_tokens": 5}}, model="m")

    assert sink.added == []


def test_an_explicit_context_stands_in_for_the_current_one(sink):
    # A stream is finished from `finally`, possibly in a context that never saw the binding.
    record_response_usage({"usage": {"prompt_tokens": 5, "completion_tokens": 5}}, model="m", context=INDEXING)

    assert sink.added == [(INDEXING, Quantity(model="m", input_tokens=5, output_tokens=5))]


@pytest.mark.parametrize(
    "response",
    [
        None,
        "not a dict",
        {},
        {"usage": None},
        {"usage": "12"},
        {"usage": {}},
        {"usage": {"prompt_tokens": 0, "completion_tokens": 0}},
        {"usage": {"prompt_tokens": "5", "completion_tokens": 2.5}},
        {"usage": {"prompt_tokens": True, "completion_tokens": -3}},
    ],
)
def test_a_response_without_usable_tokens_records_nothing(sink, response):
    # A provider that reports nothing is not a call that consumed nothing, and
    # a row of zeros would only be noise for the quota service.
    with bind_usage_context(QUESTION):
        record_response_usage(response, model="m")

    assert sink.added == []


def test_recording_without_a_sink_is_a_no_op():
    install_usage_sink(None)

    with bind_usage_context(QUESTION):
        record_response_usage({"usage": {"prompt_tokens": 5, "completion_tokens": 5}}, model="m")
        record_pages("marker", 3)
        record_audio_seconds("whisper", 3.0)


def test_a_failing_sink_never_fails_the_call_it_measures():
    class BrokenSink:
        def add(self, context, quantity):
            raise RuntimeError("ledger is down")

    install_usage_sink(BrokenSink())
    try:
        with bind_usage_context(QUESTION):
            record_response_usage({"usage": {"prompt_tokens": 5, "completion_tokens": 5}}, model="m")
            record_pages("marker", 3)
            record_audio_seconds("whisper", 3.0)
    finally:
        install_usage_sink(None)


def test_a_call_is_recorded_only_when_there_is_a_sink_and_someone_to_charge(sink):
    # Lets a caller skip work that only exists to measure (probing an audio file).
    assert is_recording() is False

    with bind_usage_context(QUESTION):
        assert is_recording() is True

    install_usage_sink(None)
    with bind_usage_context(QUESTION):
        assert is_recording() is False


def test_a_sink_removes_only_itself():
    mine, theirs = ListSink(), ListSink()
    install_usage_sink(theirs)
    try:
        remove_usage_sink(mine)
        with bind_usage_context(QUESTION):
            record_pages("marker", 3)
        assert len(theirs.added) == 1

        remove_usage_sink(theirs)
        with bind_usage_context(QUESTION):
            record_pages("marker", 3)
        assert len(theirs.added) == 1
    finally:
        install_usage_sink(None)


# ---------------------------------------------------------------------------
# Pages and seconds
# ---------------------------------------------------------------------------


def test_analysed_pages_are_recorded_for_the_parser_that_analysed_them(sink):
    with bind_usage_context(INDEXING):
        record_pages("marker", 12)

    assert sink.added == [(INDEXING, Quantity(model="marker", unit="page", units=12))]


@pytest.mark.parametrize("pages", [0, -1, None, 2.5, True, "12"])
def test_a_page_count_that_is_not_a_positive_integer_records_nothing(sink, pages):
    with bind_usage_context(INDEXING):
        record_pages("marker", pages)

    assert sink.added == []


def test_seconds_of_audio_are_recorded_to_the_millisecond(sink):
    with bind_usage_context(INDEXING):
        record_audio_seconds("whisper-large-v3", 12.34567)

    assert sink.added == [(INDEXING, Quantity(model="whisper-large-v3", unit="second", units=12.346))]


@pytest.mark.parametrize("seconds", [None, 0, -4.0, 0.0004, float("nan"), float("inf"), True, "12"])
def test_a_duration_that_cannot_be_measured_is_not_recorded_as_zero(sink, seconds):
    with bind_usage_context(INDEXING):
        record_audio_seconds("whisper", seconds)

    assert sink.added == []


# ---------------------------------------------------------------------------
# A stream
# ---------------------------------------------------------------------------


def test_a_stream_records_the_last_usage_it_reported_once(sink):
    # Some servers repeat a running total on every chunk; only the last one is the call's usage.
    with bind_usage_context(QUESTION):
        stream = StreamUsage(model="sent-name")
        stream.observe({"model": "served", "usage": {"prompt_tokens": 10, "completion_tokens": 1}})
        stream.observe({"model": "served", "usage": {"prompt_tokens": 10, "completion_tokens": 9}})
        stream.record()
        stream.record()

    assert sink.added == [(QUESTION, Quantity(model="served", input_tokens=10, output_tokens=9))]


def test_a_stream_that_reported_no_usage_records_nothing(sink):
    with bind_usage_context(QUESTION):
        stream = StreamUsage(model="m")
        stream.observe({"choices": [{"delta": {"content": "hi"}}], "usage": None})
        stream.record()

    assert sink.added == []


def test_a_stream_records_for_the_context_it_started_in(sink):
    with bind_usage_context(QUESTION):
        stream = StreamUsage(model="m")
        stream.observe({"usage": {"prompt_tokens": 4, "completion_tokens": 2}})

    stream.record()

    assert sink.added == [(QUESTION, Quantity(model="m", input_tokens=4, output_tokens=2))]


def test_a_stream_off_the_ledger_records_nothing(sink):
    # The caller brought its own endpoint: the work cost this deployment nothing.
    with bind_usage_context(QUESTION):
        stream = StreamUsage(model="m", enabled=False)
        stream.observe({"usage": {"prompt_tokens": 4, "completion_tokens": 2}})
        stream.record()

    assert sink.added == []
