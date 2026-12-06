"""Usage adds up in memory by minute until a flush hands it to the ledger.

What the quota service reads is a sum per minute, end user, partition,
operation and model, so what must hold here is what two calls share a sum with
and what they do not.
"""

from __future__ import annotations

import threading

import pytest
from core.usage import Quantity, UsageAggregator, UsageContext, UsageDelta, UsageKey, UsageTotals

QUESTION = UsageContext(user_id=3, operation="question", partition="p", end_user="instance:alice.twake.app")


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# 2026-12-07T08:10:30Z
T = 1_796_631_030.0
MINUTE = int(T // 60) * 60


def tokens(model: str = "m", input_tokens: int = 10, output_tokens: int = 2, **rest) -> Quantity:
    return Quantity(model=model, input_tokens=input_tokens, output_tokens=output_tokens, **rest)


def drained(aggregator: UsageAggregator) -> dict[UsageKey, UsageTotals]:
    return {delta.key: delta.totals for delta in aggregator.drain()}


def test_the_calls_of_one_minute_for_one_end_user_and_model_share_a_sum():
    clock = Clock(T)
    aggregator = UsageAggregator(clock=clock)

    aggregator.add(QUESTION, tokens(input_tokens=10, output_tokens=2))
    clock.now = T + 20
    aggregator.add(QUESTION, tokens(input_tokens=5, output_tokens=1, cached_input_tokens=4, reasoning_tokens=1))

    key = UsageKey(
        user_id=3,
        bucket_start=MINUTE,
        operation="question",
        end_user="instance:alice.twake.app",
        partition="p",
        model="m",
        unit="",
    )
    assert drained(aggregator) == {
        key: UsageTotals(input_tokens=15, output_tokens=3, cached_input_tokens=4, reasoning_tokens=1)
    }


def test_a_new_minute_is_a_new_sum():
    clock = Clock(T)
    aggregator = UsageAggregator(clock=clock)

    aggregator.add(QUESTION, tokens())
    clock.now = T + 60
    aggregator.add(QUESTION, tokens())

    assert sorted(key.bucket_start for key in drained(aggregator)) == [MINUTE, MINUTE + 60]


def test_the_minute_is_the_one_in_which_the_usage_was_recorded():
    aggregator = UsageAggregator(clock=Clock(MINUTE + 59.999))

    aggregator.add(QUESTION, tokens())

    assert [key.bucket_start for key in drained(aggregator)] == [MINUTE]


@pytest.mark.parametrize(
    "other",
    [
        UsageContext(user_id=4, operation="question", partition="p", end_user="instance:alice.twake.app"),
        UsageContext(user_id=3, operation="indexing", partition="p", end_user="instance:alice.twake.app"),
        UsageContext(user_id=3, operation="question", partition="q", end_user="instance:alice.twake.app"),
        UsageContext(user_id=3, operation="question", partition="p", end_user="instance:bob.twake.app"),
        UsageContext(user_id=3, operation="question", partition=None, end_user="instance:alice.twake.app"),
        UsageContext(user_id=3, operation="question", partition="p", end_user=None),
    ],
)
def test_calls_for_another_user_operation_partition_or_end_user_have_their_own_sum(other):
    aggregator = UsageAggregator(clock=Clock(T))

    aggregator.add(QUESTION, tokens())
    aggregator.add(other, tokens())

    assert len(drained(aggregator)) == 2


def test_another_model_has_its_own_sum():
    aggregator = UsageAggregator(clock=Clock(T))

    aggregator.add(QUESTION, tokens(model="a"))
    aggregator.add(QUESTION, tokens(model="b"))

    assert sorted(key.model for key in drained(aggregator)) == ["a", "b"]


def test_a_row_has_one_kind_of_quantity():
    aggregator = UsageAggregator(clock=Clock(T))

    aggregator.add(QUESTION, tokens(model="marker"))
    aggregator.add(QUESTION, Quantity(model="marker", unit="page", units=12))
    aggregator.add(QUESTION, Quantity(model="marker", unit="page", units=3))
    aggregator.add(QUESTION, Quantity(model="marker", unit="second", units=4.5))

    by_unit = {key.unit: totals for key, totals in drained(aggregator).items()}
    assert by_unit == {
        "": UsageTotals(input_tokens=10, output_tokens=2),
        "page": UsageTotals(units=15),
        "second": UsageTotals(units=4.5),
    }


def test_no_partition_and_no_end_user_are_empty_in_the_key():
    context = UsageContext(user_id=3, operation="question")
    aggregator = UsageAggregator(clock=Clock(T))

    aggregator.add(context, tokens())

    (key,) = drained(aggregator)
    assert (key.partition, key.end_user) == ("", "")


def test_draining_hands_the_sums_over_once():
    aggregator = UsageAggregator(clock=Clock(T))
    aggregator.add(QUESTION, tokens())

    assert len(aggregator.drain()) == 1
    assert aggregator.drain() == []
    assert len(aggregator) == 0


def test_what_a_failed_flush_gave_back_adds_to_what_came_since():
    aggregator = UsageAggregator(clock=Clock(T))
    aggregator.add(QUESTION, tokens(input_tokens=10, output_tokens=2))
    deltas = aggregator.drain()
    aggregator.add(QUESTION, tokens(input_tokens=1, output_tokens=1))

    aggregator.restore(deltas)

    (totals,) = drained(aggregator).values()
    assert totals == UsageTotals(input_tokens=11, output_tokens=3)


def test_the_sums_drained_are_not_changed_by_what_is_recorded_after():
    aggregator = UsageAggregator(clock=Clock(T))
    aggregator.add(QUESTION, tokens(input_tokens=10, output_tokens=2))
    (delta,) = aggregator.drain()

    aggregator.add(QUESTION, tokens(input_tokens=99, output_tokens=99))

    assert delta == UsageDelta(delta.key, UsageTotals(input_tokens=10, output_tokens=2))


def test_the_aggregator_stops_growing_when_the_ledger_stays_unreachable():
    aggregator = UsageAggregator(clock=Clock(T), max_keys=2)

    aggregator.add(QUESTION, tokens(model="a"))
    aggregator.add(QUESTION, tokens(model="b"))
    aggregator.add(QUESTION, tokens(model="c"))
    aggregator.add(QUESTION, tokens(model="a", input_tokens=5, output_tokens=0))

    totals = {key.model: totals for key, totals in drained(aggregator).items()}
    # What is already pending keeps adding up; only a new sum is turned away.
    assert set(totals) == {"a", "b"}
    assert totals["a"].input_tokens == 15
    assert aggregator.dropped == 1


def test_calls_from_several_threads_are_all_counted():
    aggregator = UsageAggregator(clock=Clock(T))

    def work():
        for _ in range(500):
            aggregator.add(QUESTION, tokens(input_tokens=1, output_tokens=1))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    (totals,) = drained(aggregator).values()
    assert totals == UsageTotals(input_tokens=4000, output_tokens=4000)
