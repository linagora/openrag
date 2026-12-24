"""The digest: the attached files summarised in full, in order, within their partitions."""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from core.chat.budget import fit_sources
from core.chat.scope import Scope
from core.prompts.attachment_summary_builder import SYSTEM_PROMPT_GROUP, SYSTEM_PROMPT_MERGE
from core.utils.text import get_num_tokens
from services.capabilities.attachment_summary import AttachmentSummarizer, _overhead, _truncate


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
    """Answers a map call with ``S(<first word of each chunk>)`` and a merge with ``M(<number of parts>)``."""

    def __init__(self, fail_on: str | None = None, reply: dict | None = None):
        self.calls: list[str] = []
        self.kwargs: list[dict] = []
        self._fail_on = fail_on
        self._reply = reply

    async def chat(self, messages, **kwargs):
        body = messages[1]["content"]
        self.calls.append(body)
        self.kwargs.append(kwargs)
        if self._reply is not None:
            return {"choices": [self._reply]}
        if self._fail_on and self._fail_on in body:
            raise RuntimeError("down")
        if "Part 1:" in body:
            merged = [line.split(":", 1)[0] for line in body.split("\n\n")[1:] if line.startswith("Part ")]
            return {"choices": [{"message": {"content": f"M({len(merged)})"}}]}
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


def _summarizer(reader, *, max_tokens=10_000, group_tokens=50, timeout=120.0) -> AttachmentSummarizer:
    config = SimpleNamespace(
        attachment_summary=SimpleNamespace(max_tokens=max_tokens, group_tokens=group_tokens, timeout=timeout)
    )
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

    docs = await _summarizer(reader, group_tokens=12).summarize(
        llm, _scope("f"), room=6 + _overhead(_chunk("f", 0)["metadata"], get_num_tokens())
    )

    merges = [c for c in llm.calls if "Part 1:" in c]
    assert len(llm.calls) - len(merges) == 8
    # A merge's result is merged again while it is still too long for the room.
    assert len(merges) > 3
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


@pytest.mark.asyncio
async def test_the_same_file_id_in_two_partitions_is_two_files_with_their_own_digest():
    reader = FakeReader(
        {
            ("a", "f"): [{**_chunk("f", n), "content": f"c{n} alpha"} for n in range(2)],
            ("b", "f"): [{**_chunk("f", n), "content": f"c{n} beta"} for n in range(2)],
        }
    )
    llm = FakeLLM()

    docs = await _summarizer(reader, max_tokens=1000).summarize(llm, _scope("f", partitions=("a", "b")), room=2000)

    assert len(docs) == 2
    assert len(llm.calls) == 2
    # Never "alpha" and "beta" in one call: the chunks of the two files are not interleaved.
    assert all(("alpha" in c) != ("beta" in c) for c in llm.calls)
    assert sorted(d.metadata["filename"] for d in docs) == ["f.txt (partition a)", "f.txt (partition b)"]
    assert all("(partition" in c for c in llm.calls)


@pytest.mark.asyncio
async def test_the_limit_and_the_room_are_shared_between_the_files_of_two_partitions():
    reader = FakeReader({(p, "f"): [_chunk("f", n, words=30) for n in range(6)] for p in ("a", "b")})
    llm = FakeLLM()

    docs = await _summarizer(reader, max_tokens=120, group_tokens=70).summarize(
        llm, _scope("f", partitions=("a", "b")), room=10_000
    )

    # 120 tokens for two files: each reads about 60, the rest is reported as unread.
    assert all("the end was not read" in d.page_content for d in docs)
    assert all("c5" not in d.page_content for d in docs)


@pytest.mark.asyncio
@pytest.mark.parametrize("room", [150, 400, 1000])
async def test_a_digest_that_fills_the_room_is_still_a_source_that_fits(room):
    reader = FakeReader({("p", "a"): [_chunk("a", 0)], ("p", "b"): [_chunk("b", 0)]})
    llm = FakeLLM(reply={"message": {"content": " ".join(["word"] * 3000)}, "finish_reason": "stop"})

    docs = await _summarizer(reader).summarize(llm, _scope("a", "b"), room=room)

    # fit_sources renders the marker, the header and the separator around each digest.
    assert fit_sources(docs, top_n=len(docs), headroom=room, length_function=get_num_tokens()) == [0, 1]


def test_a_truncated_text_ends_under_its_target():
    count = get_num_tokens()
    text = " ".join(f"w{i}" for i in range(2000))

    for target in (1, 7, 100, 999):
        assert count(_truncate(text, target, count)) <= target


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        {"message": {"content": ""}, "finish_reason": "stop"},
        {"message": {"content": None}, "finish_reason": "length"},
    ],
)
async def test_an_empty_reply_is_not_a_summary(reply):
    reader = FakeReader({("p", "f"): [_chunk("f", 0)]})

    docs = await _summarizer(reader).summarize(FakeLLM(reply=reply), _scope("f"), room=None)

    assert "no passage could be summarised" in docs[0].page_content


@pytest.mark.asyncio
async def test_a_group_never_exceeds_the_window_of_the_request():
    reader = FakeReader({("p", "f"): [_chunk("f", n, words=30) for n in range(12)]})
    llm = FakeLLM()

    await _summarizer(reader, group_tokens=6000).summarize(llm, _scope("f"), room=10_000, window=500)

    count = get_num_tokens()
    # 400 tokens go to the instructions; the group and its summary share the rest.
    assert len(llm.calls) > 1
    assert all(count(c) + kw["max_completion_tokens"] <= 500 for c, kw in zip(llm.calls, llm.kwargs, strict=True))


class ScriptedLLM:
    """A map call gets ``Z<first chunk word> <filler>`` after *delay* seconds; a merge gets *merge*."""

    def __init__(self, merge: dict | None = None, delay=lambda body: 0.0, filler: int = 30):
        self.calls: list[str] = []
        self.kwargs: list[dict] = []
        self._merge, self._delay, self._filler = merge, delay, filler

    async def chat(self, messages, **kwargs):
        body = messages[1]["content"]
        self.calls.append(body)
        self.kwargs.append(kwargs)
        await asyncio.sleep(self._delay(body))
        if "Part 1:" in body:
            return {"choices": [self._merge or {"message": {"content": "merged"}, "finish_reason": "stop"}]}
        first = next(w for w in body.split() if re.fullmatch(r"c\d+", w))
        return {"choices": [{"message": {"content": f"Z{first} " + "filler " * self._filler}}]}


def _three_groups():
    return FakeReader({("p", "f"): [_chunk("f", n, words=30) for n in range(6)]})


@pytest.mark.asyncio
async def test_the_map_and_merge_prompts_state_a_length_below_the_output_cap():
    llm = ScriptedLLM()
    target = 60 + _overhead(_chunk("f", 0)["metadata"], get_num_tokens())

    await _summarizer(_three_groups(), group_tokens=70).summarize(llm, _scope("f"), room=target)

    assert any("Part 1:" in c for c in llm.calls) and any("Part 1 of" in c for c in llm.calls)
    for body, kwargs in zip(llm.calls, llm.kwargs, strict=True):
        (words,) = re.findall(r"at most (\d+) words", body)
        # Words are fewer than tokens, and the cap leaves room for an overrun.
        assert int(words) * 2 * 1.5 <= kwargs["max_completion_tokens"]


@pytest.mark.asyncio
async def test_a_merge_cut_short_still_covers_every_partial_summary():
    cut = {"message": {"content": "Zc0 beginning only"}, "finish_reason": "length"}
    llm = ScriptedLLM(merge=cut)
    room = 60 + _overhead(_chunk("f", 0)["metadata"], get_num_tokens())

    docs = await _summarizer(_three_groups(), group_tokens=70).summarize(llm, _scope("f"), room=room)

    text = docs[0].page_content
    assert all(f"Zc{n}" in text for n in (0, 2, 4))
    assert "cut to fit" in text


@pytest.mark.asyncio
async def test_a_digest_past_the_time_limit_keeps_the_summaries_done_and_says_so():
    sem = asyncio.Semaphore(1)
    llm = ScriptedLLM(delay=lambda body: 0.0 if "Part 1 of" in body else 30.0)
    config = SimpleNamespace(attachment_summary=SimpleNamespace(max_tokens=10_000, group_tokens=70, timeout=0.5))
    summarizer = AttachmentSummarizer(reader=_three_groups(), config=config, semaphore=lambda: sem)

    started = asyncio.get_running_loop().time()
    docs = await summarizer.summarize(llm, _scope("f"), room=10_000)

    assert asyncio.get_running_loop().time() - started < 5
    text = docs[0].page_content
    assert "Zc0" in text
    assert "Zc2" not in text and "Zc4" not in text
    assert "ran out of time" in text
    # The call that was running and the one waiting for the semaphore both let it go.
    assert not sem.locked()


@pytest.mark.asyncio
async def test_a_digest_with_nothing_done_by_the_time_limit_says_so():
    llm = ScriptedLLM(delay=lambda body: 30.0)

    docs = await _summarizer(_three_groups(), group_tokens=70, timeout=0.2).summarize(llm, _scope("f"), room=10_000)

    assert "ran out of time" in docs[0].page_content


@pytest.mark.asyncio
async def test_the_cancellation_of_the_request_stops_every_call_and_frees_the_semaphore():
    sem = asyncio.Semaphore(2)
    llm = ScriptedLLM(delay=lambda body: 30.0)
    config = SimpleNamespace(attachment_summary=SimpleNamespace(max_tokens=10_000, group_tokens=70, timeout=60.0))
    summarizer = AttachmentSummarizer(reader=_three_groups(), config=config, semaphore=lambda: sem)

    task = asyncio.create_task(summarizer.summarize(llm, _scope("f"), room=10_000))
    await asyncio.sleep(0.1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert sem._value == 2


class CutLLM:
    """Every map call is cut by the output limit after two lines; *content* None gives an empty cut reply."""

    def __init__(self, content: str | None = "Zc0 first line\nsecond line\nunfinis"):
        self.calls: list[str] = []
        self.kwargs: list[dict] = []
        self._content = content

    async def chat(self, messages, **kwargs):
        body = messages[1]["content"]
        self.calls.append(body)
        self.kwargs.append(kwargs)
        if "Part 1:" in body:
            return {"choices": [{"message": {"content": "merged"}, "finish_reason": "stop"}]}
        first = next(w for w in body.split() if re.fullmatch(r"c\d+", w))
        content = None if self._content is None else self._content.replace("Zc0", f"Z{first}")
        return {"choices": [{"message": {"content": content}, "finish_reason": "length"}]}


@pytest.mark.asyncio
async def test_a_map_reply_cut_by_the_limit_is_kept_without_its_last_line_and_flagged():
    llm = CutLLM()

    docs = await _summarizer(_three_groups(), group_tokens=70).summarize(llm, _scope("f"), room=10_000)

    text = docs[0].page_content
    assert all(f"Zc{n} first line\nsecond line" in text for n in (0, 2, 4))
    assert "unfinis" not in text
    assert "only partly summarised" in text
    assert "no passage could be summarised" not in text


@pytest.mark.asyncio
async def test_a_single_line_cut_reply_is_kept_whole():
    docs = await _summarizer(_three_groups(), group_tokens=70).summarize(
        CutLLM("Zc0 one long line"), _scope("f"), room=10_000
    )

    assert "Zc0 one long line" in docs[0].page_content


@pytest.mark.asyncio
async def test_an_empty_reply_cut_by_the_limit_is_still_missing():
    docs = await _summarizer(_three_groups(), group_tokens=70).summarize(CutLLM(None), _scope("f"), room=10_000)

    assert "no passage could be summarised" in docs[0].page_content


@pytest.mark.asyncio
async def test_the_cap_is_three_times_the_length_asked_and_group_plus_cap_fit_the_window():
    reader = FakeReader({("p", "f"): [_chunk("f", n, words=30) for n in range(12)]})
    llm = FakeLLM()
    count = get_num_tokens()

    await _summarizer(reader, group_tokens=6000).summarize(llm, _scope("f"), room=60, window=700)

    assert any("Part 1:" in c for c in llm.calls)
    for body, kw in zip(llm.calls, llm.kwargs, strict=True):
        (words,) = re.findall(r"at most (\d+) words", body)
        assert kw["max_completion_tokens"] >= 3 * int(words) * 2
        assert count(body) + kw["max_completion_tokens"] <= 700


@pytest.mark.parametrize("prompt", [SYSTEM_PROMPT_GROUP, SYSTEM_PROMPT_MERGE])
def test_the_prompts_ask_for_a_description_of_tables_not_their_rows(prompt):
    assert "not every row" in prompt


@pytest.mark.asyncio
async def test_the_cap_of_a_large_group_call_is_three_times_the_length_asked():
    reader = FakeReader({("p", "f"): [_chunk("f", n, words=300) for n in range(8)]})
    llm = FakeLLM()

    await _summarizer(reader, group_tokens=2000).summarize(llm, _scope("f"), room=10_000)

    (words,) = re.findall(r"at most (\d+) words", llm.calls[0])
    assert int(words) > 100
    assert llm.kwargs[0]["max_completion_tokens"] >= 3 * int(words) * 2
