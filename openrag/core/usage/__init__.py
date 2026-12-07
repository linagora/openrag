"""Per-user accounting of what OpenRAG consumes: tokens, analysed pages, seconds of audio.

An entry point binds a :class:`UsageContext`; the clients record into the sink
that the process installed; an aggregator adds the quantities up per minute; a
ledger keeps the sums, which the usage API serves.
"""

from core.usage.aggregator import UsageAggregator
from core.usage.context import (
    Operation,
    UsageContext,
    bind_usage_context,
    current_usage_context,
    indexing_context,
    normalize_end_user,
    question_context,
)
from core.usage.cursor import decode_cursor, encode_cursor
from core.usage.models import (
    ClosedUsage,
    Quantity,
    Unit,
    UsageDelta,
    UsageKey,
    UsagePage,
    UsagePosition,
    UsageRow,
    UsageSink,
    UsageTotals,
)
from core.usage.recorder import (
    UNKNOWN_MODEL,
    StreamUsage,
    install_usage_sink,
    is_recording,
    record_audio_seconds,
    record_pages,
    record_response_usage,
    remove_usage_sink,
)

__all__ = [
    "UNKNOWN_MODEL",
    "ClosedUsage",
    "Operation",
    "Quantity",
    "StreamUsage",
    "Unit",
    "UsageAggregator",
    "UsageContext",
    "UsageDelta",
    "UsageKey",
    "UsagePage",
    "UsagePosition",
    "UsageRow",
    "UsageSink",
    "UsageTotals",
    "bind_usage_context",
    "current_usage_context",
    "decode_cursor",
    "encode_cursor",
    "indexing_context",
    "install_usage_sink",
    "is_recording",
    "normalize_end_user",
    "question_context",
    "record_audio_seconds",
    "record_pages",
    "record_response_usage",
    "remove_usage_sink",
]
