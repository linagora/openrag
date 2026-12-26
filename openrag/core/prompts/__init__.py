"""Prompt assembly helpers — pure string-formatting builders + disk loader."""

from .attachment_summary_builder import (
    build_group_messages,
    build_intent_messages,
    build_merge_messages,
)
from .calendar_anchors import calendar_anchors
from .casual_response import build_casual_response_prompt
from .chat_prompt_builder import (
    EMPTY_CONTEXT_MESSAGE,
    SOURCE_SEPARATOR,
    WebSourceLike,
    describe_source,
    documents_context,
    format_context,
    format_web_context,
    message_tokens,
    prepend_system_prompt,
    tool_definition_tokens,
)
from .contextualization_builder import (
    BASE_CHUNK_FORMAT,
    CHUNK_FORMAT,
    wrap_chunk_with_context,
)
from .contextualization_builder import (
    build_messages as build_contextualization_messages,
)
from .contextualization_builder import (
    build_user_message as build_contextualization_user_message,
)
from .map_reduce_builder import (
    SYSTEM_PROMPT_MAP,
    USER_PROMPT_TEMPLATE,
    build_map_messages,
)
from .template_loader import load_template, load_template_by_key
from .vlm_prompt_builder import (
    build_caption_messages,
    wrap_caption,
)

__all__ = [
    # template loader
    "load_template",
    "load_template_by_key",
    # chat
    "describe_source",
    "documents_context",
    "format_context",
    "format_web_context",
    "message_tokens",
    "prepend_system_prompt",
    "tool_definition_tokens",
    "SOURCE_SEPARATOR",
    "EMPTY_CONTEXT_MESSAGE",
    "WebSourceLike",
    "build_casual_response_prompt",
    # contextualization
    "BASE_CHUNK_FORMAT",
    "CHUNK_FORMAT",
    "build_contextualization_messages",
    "build_contextualization_user_message",
    "wrap_chunk_with_context",
    # calendar anchors
    "calendar_anchors",
    # map-reduce
    "build_map_messages",
    "build_group_messages",
    "build_intent_messages",
    "build_merge_messages",
    "SYSTEM_PROMPT_MAP",
    "USER_PROMPT_TEMPLATE",
    # VLM
    "build_caption_messages",
    "wrap_caption",
]
