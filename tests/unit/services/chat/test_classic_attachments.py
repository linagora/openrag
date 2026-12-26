"""The summary path of ``ClassicSteps``: the digests as sources, and the fallback to a search."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from core.chat.routing import Route
from core.chat.scope import Scope
from core.models.chat import ChatOptions
from core.models.query import Query, SearchQueries
from core.utils.text import get_num_tokens
from langchain_core.documents import Document
from services.chat.classic import ChatContext, ClassicSteps
from services.chat.prompt_settings import PartitionPromptSettings


def _steps(summarizer=None, top_n: int = 10) -> ClassicSteps:
    steps = object.__new__(ClassicSteps)
    steps._attachment_summarizer = summarizer
    steps._web = SimpleNamespace(max_tokens=1000)
    settings = PartitionPromptSettings(
        SimpleNamespace(reranker=SimpleNamespace(top_k=top_n), rag=SimpleNamespace(chat_history_depth=4))
    )
    steps._prompt_settings = settings
    return steps


def _ctx(max_prompt_tokens: int | None = None) -> ChatContext:
    return ChatContext(
        options=ChatOptions.from_metadata({}),
        route=Route.DOCUMENTS,
        partitions=["p"],
        llm="llm",
        payload={"messages": []},
        partition_configs={},
        max_prompt_tokens=max_prompt_tokens,
    )


def _digest_docs(n: int, words: int = 5) -> list[Document]:
    return [
        Document(page_content=" ".join(["digest"] * words), metadata={"filename": f"file{i}.txt", "file_id": f"f{i}"})
        for i in range(n)
    ]


def _state(docs: list[Document], room: int | None = None) -> dict:
    return {
        "queries": SearchQueries(query_list=[Query(query="q")]),
        "history": [{"role": "user", "content": "Summarize"}],
        "template": "{current_date}\n{context}",
        "current_date": "today",
        "tools_tokens": 0,
        "docs": docs,
        "room": room,
        "scope": Scope(partitions=["p"]),
        "intent": "summary",
    }


class _Summarizer:
    def __init__(self, docs):
        self._docs = docs
        self.args: tuple = ()

    async def summarize(self, *args):
        self.args = args
        return self._docs


@pytest.mark.asyncio
async def test_more_files_than_top_n_all_reach_the_prompt():
    docs = _digest_docs(12)

    update = await _steps(top_n=10).prompt(_state(docs), _ctx())

    assert len(update["docs"]) == 12
    prompt = update["answer_messages"][0]["content"]
    assert all(f"file{i}.txt" in prompt for i in range(12))
    assert "Coverage notice" not in prompt


@pytest.mark.asyncio
async def test_the_files_that_do_not_fit_are_named_in_the_prompt():
    docs = _digest_docs(4, words=300)
    room = 2 * get_num_tokens()(docs[0].page_content) + 120

    update = await _steps().prompt(_state(docs, room=room), _ctx())

    kept = {d.metadata["filename"] for d in update["docs"]}
    missing = {d.metadata["filename"] for d in docs} - kept
    assert missing
    prompt = update["answer_messages"][0]["content"]
    assert "Coverage notice" in prompt
    assert all(name in prompt.split("Coverage notice")[1] for name in missing)


@pytest.mark.asyncio
async def test_the_digests_are_the_sources_and_the_window_bounds_their_groups():
    docs = _digest_docs(1)
    summarizer = _Summarizer(docs)
    state = {"scope": Scope(partitions=["p"]), "room": 900}

    update = await _steps(summarizer).digest(state, _ctx(max_prompt_tokens=4096))

    assert update["docs"] == docs
    assert summarizer.args == ("llm", state["scope"], 900, 4096)


@pytest.mark.asyncio
async def test_files_without_text_fall_back_to_a_question():
    update = await _steps(_Summarizer([])).digest({"scope": Scope(partitions=["p"])}, _ctx())

    assert update == {"intent": "question"}
    assert not ClassicSteps.digested({"intent": "question"})
    assert ClassicSteps.digested({"intent": "summary"})
