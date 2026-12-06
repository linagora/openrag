"""Record what model calls consume, for the identity bound at the entry point.

The clients call these functions where they already read a response, and a
process installs one :class:`~core.usage.models.UsageSink` at startup. Both
halves are optional on purpose: a call made with no context bound (a script, a
route that is not an entry point) and a process with no sink record nothing,
and nothing here may fail the call it measures.
"""

from __future__ import annotations

import math

from core.observability._reporting import report_once
from core.usage.context import UsageContext, current_usage_context
from core.usage.models import Quantity, UsageSink

#: Stands in for a model name that neither the response nor the client gave.
UNKNOWN_MODEL = "unknown"

_REPORTED_AS = "usage_ledger"

_sink: UsageSink | None = None


def install_usage_sink(sink: UsageSink | None) -> None:
    """Make *sink* receive what this process records; ``None`` stops recording."""
    global _sink
    _sink = sink


def remove_usage_sink(sink: UsageSink) -> None:
    """Stop recording into *sink*, unless another one has been installed since."""
    global _sink
    if _sink is sink:
        _sink = None


def is_recording() -> bool:
    """Whether what a call consumes would be kept: a sink is installed and someone is to be charged.

    For the callers whose measuring costs something (probing an audio file),
    so that they skip it when nothing would be kept.
    """
    return _sink is not None and current_usage_context() is not None


def record_response_usage(response: object, *, model: str | None, context: UsageContext | None = None) -> None:
    """Record the OpenAI-shaped ``usage`` block of *response*, if it has one.

    The model is the one the response names (what served the call), else
    *model*, the name the client sent. An explicit *context* stands in for the
    bound one, for a caller that finishes in another context than it started in.
    """
    context = context if context is not None else current_usage_context()
    if _sink is None or context is None:
        return
    try:
        quantity = _tokens_of(response, model)
    except Exception as exc:  # noqa: BLE001 - accounting must never fail the call it measures
        report_once(_REPORTED_AS, exc)
        return
    if quantity is not None:
        _add(context, quantity)


def record_pages(model: str, pages: object, *, context: UsageContext | None = None) -> None:
    """Record *pages* analysed by the parser *model*; anything but a positive count records nothing."""
    if not _is_count(pages):
        return
    _add(context, Quantity(model=model, unit="page", units=pages))


def record_audio_seconds(model: str, seconds: object, *, context: UsageContext | None = None) -> None:
    """Record *seconds* of audio measured for *model*, to the millisecond.

    A duration that could not be measured is passed as ``None`` and records
    nothing: it is not zero seconds.
    """
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or not math.isfinite(seconds):
        return
    seconds = round(seconds, 3)
    if seconds <= 0:
        return
    _add(context, Quantity(model=model, unit="second", units=seconds))


class StreamUsage:
    """The usage of one streamed answer.

    A server that counts as it streams can report a running total on every
    chunk, so only the last report is the call's usage: it is kept as the
    chunks go by and recorded once, when the stream ends. The context is the
    one bound when the stream started, because a stream is often finished in
    another one.
    """

    def __init__(self, *, model: str | None, enabled: bool = True) -> None:
        self._model = model
        self._enabled = enabled
        self._context = current_usage_context()
        self._last: dict | None = None

    def observe(self, payload: object) -> None:
        if self._enabled and isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
            self._last = payload

    def record(self) -> None:
        payload, self._last = self._last, None
        if payload is not None:
            record_response_usage(payload, model=self._model, context=self._context)


def _add(context: UsageContext | None, quantity: Quantity) -> None:
    sink = _sink
    context = context if context is not None else current_usage_context()
    if sink is None or context is None:
        return
    try:
        sink.add(context, quantity)
    except Exception as exc:  # noqa: BLE001 - accounting must never fail the call it measures
        report_once(_REPORTED_AS, exc)


def _tokens_of(response: object, model: str | None) -> Quantity | None:
    if not isinstance(response, dict):
        return None
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    input_tokens = _count(usage.get("prompt_tokens")) or _count(usage.get("input_tokens"))
    output_tokens = _count(usage.get("completion_tokens")) or _count(usage.get("output_tokens"))
    if not input_tokens and not output_tokens:
        # A rerank server reports one number, what it read: it writes nothing.
        input_tokens = _count(usage.get("total_tokens"))
    if not input_tokens and not output_tokens:
        # A provider that reports nothing is not a call that consumed nothing.
        return None
    served = response.get("model")
    return Quantity(
        model=served if isinstance(served, str) and served.strip() else model or UNKNOWN_MODEL,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=_count(_details(usage, "prompt_tokens_details").get("cached_tokens")),
        reasoning_tokens=_count(_details(usage, "completion_tokens_details").get("reasoning_tokens")),
    )


def _details(usage: dict, name: str) -> dict:
    details = usage.get(name)
    return details if isinstance(details, dict) else {}


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _count(value: object) -> int:
    return value if _is_count(value) else 0
