"""The ``digest`` step: the attached files summarised in full, with no search.

Each file's chunks are read in document order and grouped by token budget; one
LLM call summarises each group (map), then the partial summaries are merged,
over as many rounds as it takes, until they fit the room the answer's prompt
leaves (reduce). A file past ``attachment_summary.max_tokens``, or a group whose
call fails, leaves part of the file unread: the summary then carries a notice
and the answer says the coverage is partial.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING

from core.prompts import build_group_messages, build_merge_messages
from core.utils.logging import get_logger
from core.utils.text import get_num_tokens
from langchain_core.documents import Document

if TYPE_CHECKING:
    from core.chat.ports import ChunkReader
    from core.chat.scope import Scope
    from core.config.root import Settings
    from core.llm.llm import LLM

logger = get_logger()

# Tokens a file's digest takes when the window is unknown.
_DEFAULT_DIGEST_TOKENS = 4000
_PARTIAL_NOTICE = (
    "[Coverage notice: only part of this file could be summarised ({reason}). "
    "Tell the user that the summary below is partial.]\n\n"
)


class AttachmentSummarizer:
    """One summary per attached file, from all of its chunks.

    *semaphore* bounds the concurrent LLM calls, shared with the rest of the
    process. The LLM is the one resolved for the request.
    """

    def __init__(
        self,
        *,
        reader: ChunkReader,
        config: Settings,
        semaphore: Callable[[], AbstractAsyncContextManager],
    ) -> None:
        self._reader = reader
        self._semaphore = semaphore
        self._max_tokens = config.attachment_summary.max_tokens
        self._group_tokens = config.attachment_summary.group_tokens

    async def summarize(self, llm: LLM, scope: Scope, room: int | None) -> list[Document]:
        """A Document per attached file in *scope*, the summaries together within *room* tokens.

        Files are read only in ``scope.partitions``. A file with no readable
        chunk is left out.
        """
        file_ids = scope.attachment_ids
        if not file_ids:
            return []
        partitions = await self._partitions(scope)
        allowance = self._max_tokens // len(file_ids)
        target = _DEFAULT_DIGEST_TOKENS if room is None else max(room // len(file_ids), 1)
        digests = await asyncio.gather(*(self._digest(llm, partitions, fid, allowance, target) for fid in file_ids))
        return [doc for doc in digests if doc is not None]

    async def _partitions(self, scope: Scope) -> list[str]:
        partitions = scope.partitions or []
        if "all" in partitions:
            return [row["partition"] for row in await self._reader.list_partitions()]
        return partitions

    async def _read(self, partitions: list[str], file_id: str) -> list[dict]:
        """The file's chunks in document order, from the partitions of the request only."""
        results = await asyncio.gather(
            *(self._reader.list_all_chunks(p, include_embedding=False, file_id=file_id) for p in partitions)
        )
        chunks = [chunk for rows in results for chunk in rows]
        return sorted(chunks, key=_position)

    async def _digest(
        self, llm: LLM, partitions: list[str], file_id: str, allowance: int, target: int
    ) -> Document | None:
        chunks = await self._read(partitions, file_id)
        if not chunks:
            return None
        count = get_num_tokens()
        label = _label(chunks[0]["metadata"], file_id)
        read, tokens = [], 0
        for chunk in chunks:
            tokens += count(chunk["content"] or "")
            if tokens > allowance and read:
                break
            read.append(chunk)
        reasons = []
        if len(read) < len(chunks):
            reasons.append(f"it is longer than the {allowance} tokens read per file, the end was not read")
        groups = _group(read, self._group_tokens, count)
        partials = await asyncio.gather(
            *(
                self._call(llm, build_group_messages(label, text, i, len(groups)), self._group_tokens // 2)
                for i, text in enumerate(groups, 1)
            )
        )
        if any(p is None for p in partials):
            reasons.append("some passages could not be summarised")
        summaries = [p for p in partials if p]
        if not summaries:
            return Document(
                page_content=_PARTIAL_NOTICE.format(reason="no passage could be summarised"),
                metadata=chunks[0]["metadata"],
            )
        summary, merged = await self._reduce(llm, label, summaries, target, count)
        if not merged:
            reasons.append("the summary was cut to fit the answer")
        notice = _PARTIAL_NOTICE.format(reason="; ".join(reasons)) if reasons else ""
        return Document(page_content=notice + summary, metadata=chunks[0]["metadata"])

    async def _reduce(self, llm: LLM, label: str, summaries: list[str], target: int, count) -> tuple[str, bool]:
        """The summaries as one text within *target* tokens, and whether it was not cut to fit.

        Each round merges runs of consecutive summaries; it ends when they fit.
        A failed merge, or a single summary still too long, cuts the text.
        """
        budget = max(min(self._group_tokens // 2, target), 1)
        while True:
            if sum(count(s) for s in summaries) <= target:
                return "\n\n".join(summaries), True
            if len(summaries) == 1:
                return _truncate(summaries[0], target, count), False
            groups = _group_texts(summaries, self._group_tokens, count)
            if len(groups) == len(summaries):
                # Nothing groups: merge in pairs, or the rounds would not shrink.
                groups = [summaries[i : i + 2] for i in range(0, len(summaries), 2)]
            merged = await asyncio.gather(
                *(
                    self._call(llm, build_merge_messages(label, g), budget) if len(g) > 1 else _done(g[0])
                    for g in groups
                )
            )
            if any(m is None for m in merged):
                return _truncate("\n\n".join(summaries), target, count), False
            summaries = merged

    async def _call(self, llm: LLM, messages: list[dict], max_tokens: int) -> str | None:
        try:
            async with self._semaphore():
                resp = await llm.chat(messages, max_tokens=max_tokens, temperature=0.2)
            return (resp["choices"][0]["message"]["content"] or "").strip() or None
        except Exception as e:
            logger.error("Error while summarising attached file", error=str(e))
            return None


async def _done(text: str) -> str:
    return text


def _position(chunk: dict) -> tuple[int, int]:
    meta = chunk["metadata"]
    index, _id = meta.get("chunk_index"), meta.get("_id")
    return (index if isinstance(index, int) else 0, _id if isinstance(_id, int) else 0)


def _label(metadata: dict, file_id: str) -> str:
    return str(metadata.get("filename") or metadata.get("original_filename") or file_id)


def _group(chunks: list[dict], budget: int, count) -> list[str]:
    """Consecutive chunks joined into texts of about *budget* tokens; an oversized chunk stands alone."""
    return ["\n\n".join(g) for g in _group_texts([c["content"] or "" for c in chunks], budget, count)]


def _group_texts(texts: list[str], budget: int, count) -> list[list[str]]:
    groups: list[list[str]] = []
    used = 0
    for text in texts:
        size = count(text)
        if groups and used + size <= budget:
            groups[-1].append(text)
            used += size
        else:
            groups.append([text])
            used = size
    return groups


def _truncate(text: str, target: int, count) -> str:
    """*text* cut by characters, in proportion, to about *target* tokens."""
    size = count(text)
    if size <= target:
        return text
    return text[: max(int(len(text) * target / size), 1)]
