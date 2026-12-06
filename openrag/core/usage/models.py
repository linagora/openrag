"""The values that usage is made of: what a call consumed, and the sums the ledger keeps."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from core.usage.context import Operation, UsageContext

#: ``page`` for pages a parser analysed, ``second`` for seconds of audio.
Unit = Literal["page", "second"]


@dataclass(frozen=True, slots=True)
class Quantity:
    """What one model call, or one parsing stage, consumed.

    Tokens, or ``units`` of one ``unit``: a quantity never mixes the two, which
    is what lets a row of the ledger have one kind of quantity.
    """

    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    #: Included in ``input_tokens``; when the response says so.
    cached_input_tokens: int = 0
    #: Included in ``output_tokens``; when the response says so.
    reasoning_tokens: int = 0
    unit: Unit | None = None
    units: float = 0.0


class UsageSink(Protocol):
    """Where recorded quantities go. Must be quick and must not block: it is called on the hot path."""

    def add(self, context: UsageContext, quantity: Quantity) -> None: ...


@dataclass(frozen=True, slots=True)
class UsageKey:
    """What a sum is a sum of: one minute, one user's calls for one end user, partition, operation and model."""

    #: The OpenRAG user whose key made the calls.
    user_id: int
    #: Epoch seconds of the start of the minute.
    bucket_start: int
    operation: Operation
    #: ``""`` when the work is for no end user.
    end_user: str
    #: ``""`` when the work is for no single partition.
    partition: str
    model: str
    #: ``""`` for tokens, else the :data:`Unit`.
    unit: str


@dataclass(slots=True)
class UsageTotals:
    """The sums for a :class:`UsageKey`."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    units: float = 0.0

    def add(self, other: UsageTotals) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cached_input_tokens += other.cached_input_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.units += other.units


@dataclass(frozen=True, slots=True)
class UsageDelta:
    """A sum on its way to the ledger, to be added to the one already there."""

    key: UsageKey
    totals: UsageTotals
