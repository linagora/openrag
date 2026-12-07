"""Response schemas of the usage API.

Shapes the service's page into what the quota service reads: instants in UTC
with whole seconds and a ``Z``, a whole number of pages, ``null`` where a row has
no end user, partition or units.
"""

from __future__ import annotations

from datetime import UTC, datetime

from core.usage import Operation, Unit, UsagePage, UsageRow
from pydantic import BaseModel, ConfigDict, Field


def _instant(epoch_seconds: int) -> str:
    return datetime.fromtimestamp(epoch_seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class UsageRecord(BaseModel):
    """What one end user consumed in one partition, for one operation and model, during one minute."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="Stable, and unique among the caller's rows.")
    bucket_start: str = Field(description="The start of the minute, in UTC, with ``:00`` seconds and a ``Z``.")
    operation: Operation = Field(
        description="``question`` is a question asked to OpenRAG; ``indexing`` is the work done on documents."
    )
    end_user: str | None = Field(
        description=(
            "For a question, the ``user`` field of the request when it is ``email:``, ``instance:`` or "
            "``partition:`` followed by an identifier. For indexing, ``partition:`` and the partition's name. "
            "``null`` when there is none."
        )
    )
    partition: str | None = Field(description="The partition the call was made for, ``null`` when it names none.")
    model: str = Field(description="The model or the parser that did the work.")
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    units: int | float | None = Field(description="Pages (a whole number) or seconds of audio; ``null`` for tokens.")
    unit: Unit | None = Field(description="``page``, ``second``, or ``null`` for a row of tokens.")

    @classmethod
    def from_row(cls, row: UsageRow) -> UsageRecord:
        return cls(
            id=row.id,
            bucket_start=_instant(row.bucket_start),
            operation=row.operation,
            end_user=row.end_user,
            partition=row.partition,
            model=row.model,
            input_tokens=row.input_tokens,
            output_tokens=row.output_tokens,
            units=row.units,
            unit=row.unit,
        )


class UsagePageResponse(BaseModel):
    """One page of closed rows, and what to ask for the next."""

    model_config = ConfigDict(extra="forbid")

    items: list[UsageRecord]
    next_cursor: str = Field(
        min_length=1,
        max_length=512,
        description="Always present. Pass it as ``after`` to get what follows this page, also when the page is empty.",
    )
    has_more: bool = Field(description="True when the page was cut by ``limit`` and more rows follow now.")
    closed_before: str = Field(description="Every minute before this instant is closed: its rows will not change.")

    @classmethod
    def from_page(cls, page: UsagePage) -> UsagePageResponse:
        return cls(
            items=[UsageRecord.from_row(row) for row in page.rows],
            next_cursor=page.next_cursor,
            has_more=page.has_more,
            closed_before=_instant(page.closed_before),
        )


__all__ = ["UsagePageResponse", "UsageRecord"]
