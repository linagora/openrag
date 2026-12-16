"""The digest: the attached files summarised in full, in order, within their partitions."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from core.chat.scope import Scope
from services.capabilities.attachment_summary import AttachmentSummarizer


class FakeReader:
    """Chunks by (partition, file_id), returned in a shuffled order."""

    def __init__(self, files: dict[tuple[str, str], list[dict]]):
        self._files = files
        self.read: list[tuple[str, str | None]] = []

    async def list_partitions(self):
        return [{"partition": p} for p in sorted({p for p, _ in self._files})]

    async def list_all_chunks(self, partition, include_embedding=True, file_id=None, limit=None):
        self.read.append((partition, file_id))
        return list(reversed(self._files.get((partition, file_id), [])))


class FakeLLM:
    """Answers a map call with ``S(<first word of each chunk>)`` and a merge with ``M(...)``."""

    def __init__(self, fail_on: str | None = None):
        self.calls: list[str] = []
        self._fail_on = fail_on

    async def chat(self, messages, **kwargs):
        body = messages[1]["content"]
        self.calls.append(body)
        if self._fail_on and self._fail_on in body:
            raise RuntimeError("down")
        if "Part 1:" in body:
            merged = [line.split(":", 1)[0] for line in body.split("\n\n")[1:]]
            return {"choices": [{"message": {"content": "M(" + "+".join(merged) + ")"}}]}
        words = [w for w in body.split() if w.startswith("c")]
        return {"choices": [{"message": {"content": "S(" + ",".join(words) + ")"}}]}


@asynccontextmanager
async def _no_semaphore():
    yield


def _chunk(file_id: str, n: int, words: int = 1) -> dict:
    return {
        "content": " ".join([f"c{n}"] + ["x"] * (words - 1)),
        "metadata": {"_id": 100 + n, "chunk_index": n, "file_id": file_id, "filename": f"{file_id}.txt", "source": "s"},
    }


def _summarizer(reader, *, max_tokens=10_000, group_tokens=50) -> AttachmentSummarizer:
    config = SimpleNamespace(attachment_summary=SimpleNamespace(max_tokens=max_tokens, group_tokens=group_tokens))
    return AttachmentSummarizer(reader=reader, config=config, semaphore=_no_semaphore)


def _scope(*file_ids, partitions=("p",)) -> Scope:
    return Scope(list(partitions), list(file_ids), "attachment", list(file_ids))


@pytest.mark.asyncio
async def test_a_file_is_read_in_document_order_whatever_order_the_store_returns():
    reader = FakeReader({("p", "f"): [_chunk("f", n) for n in (3, 1, 2, 0)]})
    llm = FakeLLM()

    docs = await _summarizer(reader).summarize(llm, _scope("f"), room=None)

    assert len(llm.calls) == 1
    body = llm.calls[0]
    assert body.index("c0") < body.index("c1") < body.index("c2") < body.index("c3")
    assert docs[0].page_content == "S(c0,c1,c2,c3)"


@pytest.mark.asyncio
async def test_chunks_are_grouped_by_token_budget_and_every_group_is_covered():
    reader = FakeReader({("p", "f"): [_chunk("f", n, words=30) for n in range(6)]})
    llm = FakeLLM()

    docs = await _summarizer(reader, group_tokens=70).summarize(llm, _scope("f"), room=10_000)

    # 6 chunks of ~30 tokens: two per group, three map calls, no merge needed in a large room.
    assert len(llm.calls) == 3
    assert docs[0].page_content == "S(c0,c1)\n\nS(c2,c3)\n\nS(c4,c5)"
    assert "Coverage notice" not in docs[0].page_content


@pytest.mark.asyncio
async def test_summaries_are_merged_over_several_rounds_until_they_fit_the_room():
    reader = FakeReader({("p", "f"): [_chunk("f", n, words=30) for n in range(8)]})
    llm = FakeLLM()

    docs = await _summarizer(reader, group_tokens=12).summarize(llm, _scope("f"), room=12)

    merges = [c for c in llm.calls if "Part 1:" in c]
    assert len(llm.calls) - len(merges) == 8
    # A merge's result is merged again while it is still too long for the room.
    assert len(merges) > 2
    assert any("M(" in c for c in merges)
    assert docs[0].page_content.startswith("M(")


@pytest.mark.asyncio
async def test_a_file_past_the_limit_is_summarised_in_part_and_says_so():
    reader = FakeReader({("p", "f"): [_chunk("f", n, words=30) for n in range(10)]})
    llm = FakeLLM()

    docs = await _summarizer(reader, max_tokens=100, group_tokens=70).summarize(llm, _scope("f"), room=10_000)

    text = docs[0].page_content
    assert text.startswith("[Coverage notice")
    assert "partial" in text
    assert "c9" not in text
    assert "c0" in text


@pytest.mark.asyncio
async def test_a_failed_group_is_reported_and_the_other_groups_are_kept():
    reader = FakeReader({("p", "f"): [_chunk("f", n, words=30) for n in range(4)]})
    llm = FakeLLM(fail_on="c2")

    docs = await _summarizer(reader, group_tokens=70).summarize(llm, _scope("f"), room=10_000)

    text = docs[0].page_content
    assert "Coverage notice" in text
    assert "S(c0,c1)" in text


@pytest.mark.asyncio
async def test_a_file_whose_every_group_failed_still_tells_the_model():
    reader = FakeReader({("p", "f"): [_chunk("f", 0)]})

    docs = await _summarizer(reader).summarize(FakeLLM(fail_on="c0"), _scope("f"), room=None)

    assert "no passage could be summarised" in docs[0].page_content


@pytest.mark.asyncio
async def test_each_file_is_a_source_that_keeps_what_opens_it():
    reader = FakeReader({("p", "a"): [_chunk("a", 0)], ("p", "b"): [_chunk("b", 0)]})

    docs = await _summarizer(reader).summarize(FakeLLM(), _scope("a", "b"), room=None)

    assert [d.metadata["filename"] for d in docs] == ["a.txt", "b.txt"]
    assert all({"_id", "source", "file_id"} <= set(d.metadata) for d in docs)


@pytest.mark.asyncio
async def test_a_file_is_only_read_in_the_partitions_of_the_request():
    reader = FakeReader(
        {
            ("p", "f"): [_chunk("f", 0)],
            ("secret", "f"): [{**_chunk("f", 1), "content": "c1 private"}],
        }
    )
    llm = FakeLLM()

    docs = await _summarizer(reader).summarize(llm, _scope("f", partitions=("p",)), room=None)

    assert reader.read == [("p", "f")]
    assert "private" not in " ".join(llm.calls)
    assert docs[0].page_content == "S(c0)"


@pytest.mark.asyncio
async def test_the_wildcard_partition_reads_every_partition():
    reader = FakeReader({("p", "f"): [_chunk("f", 0)], ("q", "g"): [_chunk("g", 0)]})

    await _summarizer(reader).summarize(FakeLLM(), _scope("f", partitions=("all",)), room=None)

    assert sorted(reader.read) == [("p", "f"), ("q", "f")]


@pytest.mark.asyncio
async def test_a_file_without_chunks_is_left_out():
    docs = await _summarizer(FakeReader({})).summarize(FakeLLM(), _scope("f"), room=None)

    assert docs == []
