"""Who a model call is for: the identity that a request or a file gives to every call below it.

The context is read by the clients, deep under the entry points that set it, so what
matters is where it reaches (tasks started inside the block) and where it does not
(a request next to it, the code after the block).
"""

from __future__ import annotations

import asyncio

import pytest
from core.usage import (
    UsageContext,
    bind_usage_context,
    current_usage_context,
    indexing_context,
    normalize_end_user,
    question_context,
)

# ---------------------------------------------------------------------------
# The end user
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "instance:alice.twake.app",
        "instance:alice.twake.app:8080",
        "email:alice@example.org",
        "partition:alice.twake.app",
    ],
)
def test_a_typed_identifier_is_kept_as_it_was_sent(value):
    assert normalize_end_user(value) == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "alice",
        "user-1234",
        "instance:",
        "instance:two words",
        "instance:" + "a" * 301,
        "uuid:2b0f3f0e-1f0a-4b3c-9c1a-5b6f2f3c7d11",
        "Instance:alice.twake.app",
        42,
        ["instance:alice.twake.app"],
    ],
)
def test_anything_else_is_no_end_user(value):
    # The usage API promises a typed identifier or nothing: a free-form `user`
    # from another client must not reach the quota service as one.
    assert normalize_end_user(value) is None


# ---------------------------------------------------------------------------
# A question
# ---------------------------------------------------------------------------


def test_a_question_carries_the_caller_the_partition_and_the_user_field():
    context = question_context(user_id=7, partitions=["alice.twake.app"], request_user="instance:alice.twake.app")

    assert context == UsageContext(
        user_id=7,
        operation="question",
        partition="alice.twake.app",
        end_user="instance:alice.twake.app",
    )


def test_a_question_over_several_partitions_names_none_of_them():
    context = question_context(user_id=7, partitions=["a", "b"], request_user=None)

    assert context.partition is None


@pytest.mark.parametrize("partitions", [None, [], ["all"]])
def test_a_question_that_searches_no_single_partition_names_none(partitions):
    # `None` is the assistant without documents; `all` is the reserved name that
    # stands for every partition, not a partition of its own.
    context = question_context(user_id=7, partitions=partitions, request_user=None)

    assert context.partition is None


def test_a_question_without_a_user_field_has_no_end_user():
    context = question_context(user_id=7, partitions=["p"], request_user=None)

    assert context.end_user is None


# ---------------------------------------------------------------------------
# Indexing
# ---------------------------------------------------------------------------


def test_the_end_user_of_indexing_is_its_partition():
    context = indexing_context(user_id=7, partition="alice.twake.app")

    assert context == UsageContext(
        user_id=7,
        operation="indexing",
        partition="alice.twake.app",
        end_user="partition:alice.twake.app",
    )


def test_indexing_for_no_user_has_no_context():
    # Nobody's key could read what it would record.
    assert indexing_context(user_id=None, partition="p") is None


# ---------------------------------------------------------------------------
# Where the context reaches
# ---------------------------------------------------------------------------


def test_there_is_no_context_outside_a_block():
    assert current_usage_context() is None


def test_the_context_lasts_for_the_block_only():
    context = question_context(user_id=1, partitions=None, request_user=None)

    with bind_usage_context(context):
        assert current_usage_context() == context

    assert current_usage_context() is None


async def test_the_context_reaches_the_tasks_started_inside_the_block():
    context = question_context(user_id=1, partitions=["p"], request_user=None)

    async def read():
        return current_usage_context()

    with bind_usage_context(context):
        seen = await asyncio.gather(asyncio.create_task(read()), asyncio.to_thread(current_usage_context))

    assert seen == [context, context]


async def test_concurrent_requests_keep_their_own_context():
    first = question_context(user_id=1, partitions=["a"], request_user=None)
    second = question_context(user_id=2, partitions=["b"], request_user=None)
    both_bound = asyncio.Barrier(2)

    async def request(context):
        with bind_usage_context(context):
            await both_bound.wait()
            await asyncio.sleep(0)
            return current_usage_context()

    seen = await asyncio.gather(request(first), request(second))

    assert seen == [first, second]


async def test_a_context_bound_in_a_task_stays_in_that_task():
    context = question_context(user_id=1, partitions=["p"], request_user=None)
    bound = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        with bind_usage_context(context):
            bound.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await bound.wait()

    assert current_usage_context() is None
    release.set()
    await task


async def test_closing_a_block_in_another_context_does_not_raise():
    # An abandoned stream is closed by the event loop, in a context that never
    # saw the binding: the generator's `finally` must not turn that into an error.
    context = question_context(user_id=1, partitions=["p"], request_user=None)

    async def stream():
        with bind_usage_context(context):
            yield "chunk"

    generator = stream()
    await generator.__anext__()

    await asyncio.create_task(generator.aclose())
