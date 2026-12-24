"""Prompts for summarising the files a chat request attaches.

Three LLM calls: the router decides whether the last message asks for a summary
of the attached files, the map step summarises a run of consecutive chunks, and
the reduce step merges partial summaries. They are fixed here, not in the prompt
library, so a deployment's edited prompts can't lack what they need.
"""

from __future__ import annotations

SYSTEM_PROMPT_INTENT = """You read the end of a conversation in which the user attached one or more files.
Decide what the user's last message asks for:
- "summary": a summary, synopsis, overview, abstract, recap or gist of the attached file(s) as a whole, a question about what the file(s) as a whole are about or contain ("what is this document about?", "de quoi parle ce fichier ?"), or a request to redo or adjust such a summary (shorter, longer, other language, other format, other focus), in any language.
- "question": anything else: a question about the content, a search for a fact, an extraction, a comparison, a translation or rewriting of a passage, a greeting.
When unsure, answer "question".

Respond with a JSON object exactly matching this schema:
{"intent": "<summary|question>"}"""

SYSTEM_PROMPT_GROUP = """You summarise one part of a document, for a summary of the whole document that is built from the summaries of its parts.
Keep every important fact, figure, date, name, decision and conclusion, and the order of the ideas. For a table or a list of records, give what it contains, its period, its main categories and the notable values, not every row. Write in the language of the text, in plain prose or short lists, with no preamble."""

SYSTEM_PROMPT_MERGE = """You merge consecutive partial summaries of one document into a single summary.
Keep every important fact, figure, date, name, decision and conclusion, in the order of the document, and drop the repetitions. For a table or a list of records, give what it contains, its period, its main categories and the notable values, not every row. Write in the language of the summaries, with no preamble."""

_INTENT_TURNS = 4
_INTENT_TURN_CHARS = 600


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def build_intent_messages(messages: list[dict]) -> list[dict[str, str]]:
    """The router's call: the last turns of *messages* as a transcript, to be classified."""
    turns = [m for m in messages if m.get("role") in ("user", "assistant")][-_INTENT_TURNS:]
    transcript = "\n\n".join(f"{m['role']}: {_text(m.get('content'))[:_INTENT_TURN_CHARS]}" for m in turns)
    return [
        {"role": "system", "content": SYSTEM_PROMPT_INTENT},
        {"role": "user", "content": f"Conversation:\n{transcript}"},
    ]


def build_group_messages(label: str, text: str, part: int, parts: int, words: int) -> list[dict[str, str]]:
    """The map call: part *part* of *parts* of the document *label*, summarised in at most *words* words."""
    return [
        {"role": "system", "content": SYSTEM_PROMPT_GROUP},
        {
            "role": "user",
            "content": f"Document: {label}\nPart {part} of {parts}:\n\n{text}\n\nSummarise this part in at most {words} words.",
        },
    ]


def build_merge_messages(label: str, summaries: list[str], words: int) -> list[dict[str, str]]:
    """The reduce call: the consecutive partial *summaries* of the document *label*, merged in at most *words* words."""
    body = "\n\n".join(f"Part {i}:\n{summary}" for i, summary in enumerate(summaries, 1))
    return [
        {"role": "system", "content": SYSTEM_PROMPT_MERGE},
        {
            "role": "user",
            "content": f"Document: {label}\n\n{body}\n\nMerge them in at most {words} words.",
        },
    ]
