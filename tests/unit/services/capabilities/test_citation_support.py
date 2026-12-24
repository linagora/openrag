import json
from contextlib import asynccontextmanager

import pytest
from services.capabilities.citation_support import CitationSupportVerifier, _split_sentences


class FakeLLM:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return {
            "choices": [
                {"message": {"content": self.response}}
            ]
        }


@asynccontextmanager
async def _no_semaphore():
    yield


def _verifier():
    return CitationSupportVerifier(semaphore=_no_semaphore)


@pytest.mark.asyncio
async def test_sentences_without_citations_are_marked_no_citation():
    llm = FakeLLM(response="")

    result = await _verifier().verify(
        answer="Paris is the capital of France. Berlin is the capital of Germany.",
        evidence=[{"number": 1, "text": "Paris is the capital of France."}],
        citations=set(),
        llm=llm,
    )

    assert result == [
        {
            "sentence": "Paris is the capital of France.",
            "status": "no_citation",
            "source_numbers": [],
        },
        {
            "sentence": "Berlin is the capital of Germany.",
            "status": "no_citation",
            "source_numbers": [],
        },
    ]

    assert llm.calls == []


@pytest.mark.asyncio
async def test_verifies_sentences_against_cited_evidence_in_one_llm_call():
    llm = FakeLLM(
        response=json.dumps({
            "results": [
                {"sentence_index": 0, "status": "supported"},
                {"sentence_index": 1, "status": "not_supported"},
            ]
        })
    )

    result = await _verifier().verify(
        answer=(
            "Paris is the capital of France. "
            "Berlin is the capital of Germany."
        ),
        evidence=[
            {"number": 1, "text": "Paris is the capital of France."},
            {"number": 2, "text": "Munich is the capital of Germany."},
        ],
        citations={1, 2},
        llm=llm,
    )

    assert result == [
        {
            "sentence": "Paris is the capital of France.",
            "status": "supported",
            "source_numbers": [1, 2],
        },
        {
            "sentence": "Berlin is the capital of Germany.",
            "status": "not_supported",
            "source_numbers": [1, 2],
        },
    ]

    assert len(llm.calls) == 1


@pytest.mark.asyncio
async def test_invalid_judge_response_does_not_return_unverified_results():
    llm = FakeLLM(response="this is not valid json")

    result = await _verifier().verify(
        answer="Paris is the capital of France.",
        evidence=[{"number": 1, "text": "Paris is the capital of France."}],
        citations={1},
        llm=llm,
    )

    assert result is None
    assert len(llm.calls) == 1


@pytest.mark.asyncio
async def test_judge_receives_only_cited_evidence():
    llm = FakeLLM(
        response=json.dumps({
            "results": [
                {"sentence_index": 0, "status": "supported"},
            ]
        })
    )

    result = await _verifier().verify(
        answer="Paris is the capital of France.",
        evidence=[
            {"number": 1, "text": "Berlin is the capital of Germany."},
            {"number": 2, "text": "Paris is the capital of France."},
            {"number": 3, "text": "Rome is the capital of Italy."},
        ],
        citations={2},
        llm=llm,
    )

    judge_input = json.loads(llm.calls[0][0][1]["content"])

    assert judge_input["evidence"] == [
        {"number": 2, "text": "Paris is the capital of France."}
    ]
    assert result[0]["source_numbers"] == [2]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Dr. Smith works in the U.S. office. Next sentence.",
            [
                "Dr. Smith works in the U.S. office.",
                "Next sentence.",
            ],
        ),
        (
            "Dr. Josh works at Google.\nHe is a researcher.",
            [
                "Dr. Josh works at Google.",
                "He is a researcher.",
            ],
        ),
        (
            "She lives in the U.S. Next sentence.",
            ["She lives in the U.S. Next sentence."],
        ),
        (
            "Use e.g. this example. Then continue.",
            ["Use e.g. this example.", "Then continue."],
        ),
        (
            "The U.S. Government announced a new policy. It starts today.",
            [
                "The U.S. Government announced a new policy.",
                "It starts today.",
            ],
        ),
        (
            '"That is correct." Next claim.',
            ['"That is correct."', "Next claim."],
        ),
        (
            "The value is 3.14. It changed.",
            ["The value is 3.14.", "It changed."],
        ),
        (
            "First claim. Second claim? Third claim!",
            ["First claim.", "Second claim?", "Third claim!"],
        ),

    ],
)
def test_split_sentences_handles_common_boundaries(text, expected):
    assert _split_sentences(text) == expected


@pytest.mark.asyncio
async def test_judge_receives_request_llm_override_metadata():
    metadata = {
        "llm_override": {
            "model": "custom-model",
        }
    }

    llm = FakeLLM(
        response=json.dumps({
            "results": [
                {"sentence_index": 0, "status": "supported"},
            ]
        })
    )

    await _verifier().verify(
        answer="Paris is the capital of France.",
        evidence=[
            {"number": 1, "text": "Paris is the capital of France."}
        ],
        citations={1},
        llm=llm,
        metadata=metadata,
    )

    assert llm.calls[0][1]["metadata"] == metadata


def test_split_sentences_handles_long_unspaced_punctuation_run():
    text = "!" * 16_000 + "x"

    assert _split_sentences(text) == [text]


def test_split_sentences_preserves_literal_u_e000():
    text = "The marker \uE000 is literal. Another sentence."

    assert _split_sentences(text) == [
        "The marker \uE000 is literal.",
        "Another sentence.",
    ]

@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "「東京は日本の首都です。」次の文です。",
            ["「東京は日本の首都です。」", "次の文です。"],
        ),
        (
            "『引用です。』次の文です。",
            ["『引用です。』", "次の文です。"],
        ),
    ],
)
def test_split_sentences_keeps_cjk_closing_quotes_with_sentence(text, expected):
    assert _split_sentences(text) == expected

@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "第一句。第二句。",
            ["第一句。", "第二句。"],
        ),
        (
            "これは最初の文です。これは二番目の文です。",
            ["これは最初の文です。", "これは二番目の文です。"],
        ),
        (
            "これは質問ですか？これは別の文です！",
            ["これは質問ですか？", "これは別の文です！"],
        ),
    ],
)
def test_split_sentences_handles_full_width_terminators(text, expected):
    assert _split_sentences(text) == expected

@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "The answer is No. Paris is the capital.",
            ["The answer is No.", "Paris is the capital."],
        ),
        (
            "I said no. Then I left.",
            ["I said no.", "Then I left."],
        ),
        (
            "Item No. 5 is listed. Next item.",
            ["Item No. 5 is listed.", "Next item."],
        ),
    ],
)
def test_split_sentences_handles_no_abbreviation_context(text, expected):
    assert _split_sentences(text) == expected
