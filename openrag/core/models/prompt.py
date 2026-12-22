"""Prompt domain models."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class PromptType(str, Enum):
    SYS_PROMPT = "sys_prompt"
    QUERY_CONTEXTUALIZER = "query_contextualizer"
    CHUNK_CONTEXTUALIZER = "chunk_contextualizer"
    IMAGE_CAPTIONING = "image_captioning"
    HYDE = "hyde"
    MULTI_QUERY = "multi_query"
    SPOKEN_STYLE_ANSWER = "spoken_style_answer"
    TOPIC_TAGGER = "topic_tagger"
    ASR_TRANSCRIPTION = "asr_transcription"
    AGENT = "agent"


#: Types of features that were removed: the ``hyde`` and ``multiQuery``
#: retrievers. Their stored prompts stay valid so an admin can read and delete
#: them, but they are no longer seeded and no new one can be created.
RETIRED_PROMPT_TYPES = frozenset({PromptType.HYDE.value, PromptType.MULTI_QUERY.value})


class Prompt(BaseModel):
    """A prompt template stored in the library."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    prompt_type: str = ""
    name: str = ""
    content: str = ""
    is_default: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class ResolvedPrompt:
    """Prompt text plus stable, content-free provenance for diagnostics."""

    content: str
    name: str | None
    source: Literal["named", "default", "disk-seed", "native"]
    content_hash: str

    @classmethod
    def create(
        cls,
        content: str,
        *,
        name: str | None,
        source: Literal["named", "default", "disk-seed", "native"],
    ) -> ResolvedPrompt:
        return cls(
            content=content,
            name=name,
            source=source,
            content_hash=hashlib.sha256(content.encode()).hexdigest(),
        )
