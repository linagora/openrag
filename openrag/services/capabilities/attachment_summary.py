"""The ``digest`` step: the attached files summarised in full, with no search.

Each file's chunks are read in document order and grouped by token budget; one
LLM call summarises each group (map), then the partial summaries are merged,
over as many rounds as it takes, until they fit the room the answer's prompt
leaves (reduce). A file past ``attachment_summary.max_tokens``, or a group whose
call fails or does not finish before ``attachment_summary.timeout``, leaves part
of the file unread: the summary then carries a notice and the answer says the
coverage is partial. The merge keeps a share of the time for itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, NamedTuple

from core.prompts import SOURCE_SEPARATOR, build_group_messages, build_merge_messages, describe_source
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
# The instructions and the label of a map or merge call.
_CALL_OVERHEAD_TOKENS = 400
_WORST_REASONS = (
    "it is longer than the 000000 tokens read per file, the end was not read; "
    "some passages could not be summarised; the summary ran out of time; some passages are only partly summarised; "
    "the summary was cut to fit the answer"
)
# The share of the time limit the map calls may take; the merge keeps the rest.
_MAP_TIME_SHARE = 0.7
# Words asked per token of summary: below one, as a token is less than a word in some languages.
_WORDS_PER_TOKEN = 0.5
# A map summary is about this fraction of its group, less when the digest's target is smaller.
_MAP_RATIO = 8
_PARTIAL_NOTICE = (
    "[Coverage notice: only part of this file could be summarised ({reason}). "
    "Tell the user that the summary below is partial.]\n\n"
)


class _File(NamedTuple):
    label: str
    chunks: list[dict]
    metadata: dict


class _Run:
    """The time left to one file's digest, and whether a call ran out of it or was cut short."""

    def __init__(self, start: float, deadline: float) -> None:
        self.deadline = deadline
        self.map_until = start + _MAP_TIME_SHARE * (deadline - start)
        self.timed_out = False
        self.cut = False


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
        self._timeout = config.attachment_summary.timeout

    async def summarize(self, llm: LLM, scope: Scope, room: int | None, window: int | None = None) -> list[Document]:
        """A Document per attached file in *scope*, the summaries together within *room* tokens.

        Files are read only in ``scope.partitions``; a file id in several of
        them is as many files, each with its own digest. *window* is the
        prompt size the model takes: a group and its summary must fit in it.
        A file with no readable chunk is left out. All the files share the
        time limit; what is not summarised by then is reported as not covered.
        """
        file_ids = scope.attachment_ids
        if not file_ids:
            return []
        loop = asyncio.get_running_loop()
        start = loop.time()
        files = await self._read(await self._partitions(scope), file_ids)
        if not files:
            return []
        group_tokens = self._group_tokens if window is None else min(self._group_tokens, _fit_group(window))
        allowance = self._max_tokens // len(files)
        target = _DEFAULT_DIGEST_TOKENS if room is None else max(room // len(files), 1)
        run_args = (start, start + self._timeout)
        digests = await asyncio.gather(
            *(self._digest(llm, f, allowance, target, group_tokens, _Run(*run_args)) for f in files)
        )
        return list(digests)

    async def _partitions(self, scope: Scope) -> list[str]:
        partitions = scope.partitions or []
        if "all" in partitions:
            return [row["partition"] for row in await self._reader.list_partitions()]
        return partitions

    async def _read(self, partitions: list[str], file_ids: list[str]) -> list[_File]:
        """The chunks of each file, in document order, per partition of the request that holds it."""
        pairs = [(p, fid) for fid in file_ids for p in partitions]
        results = await asyncio.gather(
            *(self._reader.list_all_chunks(p, include_embedding=False, file_id=fid) for p, fid in pairs)
        )
        found = [(p, fid, sorted(rows, key=_position)) for (p, fid), rows in zip(pairs, results, strict=True) if rows]
        shared = {fid for fid in file_ids if sum(1 for _, f, _ in found if f == fid) > 1}
        files = []
        for partition, fid, chunks in found:
            metadata = dict(chunks[0]["metadata"])
            label = _label(metadata, fid)
            if fid in shared:
                # The same id in two partitions is two files: tell them apart.
                label = f"{label} (partition {partition})"
                metadata["filename"] = label
            files.append(_File(label=label, chunks=chunks, metadata=metadata))
        return files

    async def _digest(
        self, llm: LLM, file: _File, allowance: int, target: int, group_tokens: int, run: _Run
    ) -> Document:
        count = get_num_tokens()
        chunks, label = file.chunks, file.label
        overhead = _overhead(file.metadata, count)
        target = max(target - overhead, 1)
        read, tokens = [], 0
        for chunk in chunks:
            tokens += count(chunk["content"] or "")
            if tokens > allowance and read:
                break
            read.append(chunk)
        reasons = []
        if len(read) < len(chunks):
            reasons.append(f"it is longer than the {allowance} tokens read per file, the end was not read")
        groups = _group(read, group_tokens, count)
        # The partials together should fit the target, or the merge has rounds to do.
        tokens = max(min(group_tokens // _MAP_RATIO, target // len(groups)), 1)
        partials = await asyncio.gather(
            *(
                self._call(
                    llm,
                    build_group_messages(label, text, i, len(groups), _words(tokens)),
                    tokens,
                    run,
                    run.map_until,
                    keep_cut=True,
                )
                for i, text in enumerate(groups, 1)
            )
        )
        if any(p is None for p in partials):
            reasons.append("the summary ran out of time" if run.timed_out else "some passages could not be summarised")
        if run.cut:
            reasons.append("some passages are only partly summarised")
        summaries = [p for p in partials if p]
        if not summaries:
            reason = "the summary ran out of time" if run.timed_out else "no passage could be summarised"
            return Document(page_content=_PARTIAL_NOTICE.format(reason=reason), metadata=file.metadata)
        summary, merged = await self._reduce(llm, label, summaries, target, group_tokens, count, run)
        if not merged:
            reasons.append("the summary was cut to fit the answer")
        notice = _PARTIAL_NOTICE.format(reason="; ".join(reasons)) if reasons else ""
        return Document(page_content=notice + summary, metadata=file.metadata)

    async def _reduce(
        self, llm: LLM, label: str, summaries: list[str], target: int, group_tokens: int, count, run: _Run
    ) -> tuple[str, bool]:
        """The summaries as one text within *target* tokens, and whether it was not cut to fit.

        Each round merges runs of consecutive summaries; it ends when they fit.
        A failed or late merge, a merge that does not shrink the text, or a
        single summary still too long, cuts the text: each summary by its share.
        """
        while True:
            joined = "\n\n".join(summaries)
            size = count(joined)
            if size <= target:
                return joined, True
            if len(summaries) == 1:
                return _truncate(summaries[0], target, count), False
            groups = _group_texts(summaries, group_tokens, count)
            if len(groups) == len(summaries):
                # Nothing groups: merge in pairs, or the rounds would not shrink.
                groups = [summaries[i : i + 2] for i in range(0, len(summaries), 2)]
            tokens = max(min(target // len(groups), group_tokens // 2), 1)
            merged = await asyncio.gather(
                *(
                    self._call(llm, build_merge_messages(label, g, _words(tokens)), tokens, run, run.deadline)
                    if len(g) > 1
                    else _done(g[0])
                    for g in groups
                )
            )
            if any(m is None for m in merged) or count("\n\n".join(merged)) >= size:
                return _share(summaries, target, count), False
            summaries = merged

    async def _call(
        self, llm: LLM, messages: list[dict], tokens: int, run: _Run, until: float, keep_cut: bool = False
    ) -> str | None:
        """The reply, or ``None`` when the call failed, ran past *until*, or the reply is empty or cut short.

        With *keep_cut*, a reply cut by the output limit is kept without its
        unfinished last line, and the run is marked as cut.

        The wait for the semaphore counts towards *until*; a call cancelled
        there lets it go. The caller's own cancellation goes through.
        """
        remaining = max(until - asyncio.get_running_loop().time(), 0)
        try:
            resp = await asyncio.wait_for(self._chat(llm, messages, tokens), timeout=remaining)
            choice = resp["choices"][0]
            text = (choice["message"]["content"] or "").strip()
        except TimeoutError:
            run.timed_out = True
            logger.warning("Summary of an attached file ran out of time")
            return None
        except Exception as e:
            logger.error("Error while summarising attached file", error=str(e))
            return None
        if choice.get("finish_reason") == "length":
            logger.warning("Summary of an attached file cut short by the output limit")
            if not keep_cut or not text:
                return None
            run.cut = True
            lines = text.splitlines()
            return "\n".join(lines[:-1]).strip() or text if len(lines) > 1 else text
        return text or None

    async def _chat(self, llm: LLM, messages: list[dict], tokens: int) -> dict:
        # The cap sits above the length asked for, so a slight overrun is not a cut.
        async with self._semaphore():
            return await llm.chat(messages, max_completion_tokens=_cap(tokens), temperature=0.2)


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
    """*text* cut by characters until it is within *target* tokens."""
    while (size := count(text)) > target and len(text) > 1:
        text = text[: max(min(int(len(text) * target / size), len(text) - 1), 1)]
    return text


def _share(summaries: list[str], target: int, count) -> str:
    """The summaries joined within *target* tokens, each cut to its share so that all of them are in."""
    per = max((target - 2 * (len(summaries) - 1)) // len(summaries), 1)
    while True:
        text = "\n\n".join(_truncate(s, per, count) for s in summaries)
        size = count(text)
        if size <= target or per == 1:
            return text
        per = max(per * target // size - 1, 1)


def _words(tokens: int) -> int:
    return max(int(tokens * _WORDS_PER_TOKEN), 1)


def _cap(tokens: int) -> int:
    """The output limit of a call asked for *tokens*."""
    return max(tokens * 3, tokens + 256)


def _overhead(metadata: dict, count) -> int:
    """Tokens the prompt adds around a digest: source marker and header, separator, and the coverage notice."""
    return count(
        f"[Source 99]\n{describe_source(metadata)}\n{SOURCE_SEPARATOR}" + _PARTIAL_NOTICE.format(reason=_WORST_REASONS)
    )


def _fit_group(window: int) -> int:
    """The largest group whose summary still fits in *window* with it and the instructions."""
    return max((window - _CALL_OVERHEAD_TOKENS) * 2 // 5, 1)
