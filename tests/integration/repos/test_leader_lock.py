"""``PgLeaderLock`` against a real Postgres: one holder at a time, freed when its session ends."""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


async def test_one_process_holds_it_and_the_next_gets_it_when_the_first_stops(postgres_store):
    async with postgres_store.leader_lock("sweep").try_hold() as first:
        assert first is not None and await first.is_held()
        async with postgres_store.leader_lock("sweep").try_hold() as second:
            assert second is None
        async with postgres_store.leader_lock("another job").try_hold() as other:
            assert other is not None

    async with postgres_store.leader_lock("sweep").try_hold() as second:
        assert second is not None


async def test_a_holder_whose_session_postgres_ended_knows_it_and_the_lock_is_free(postgres_store):
    async with postgres_store.leader_lock("sweep").try_hold() as session:
        await postgres_store.pool.execute(
            """
            SELECT pg_terminate_backend(pid, 5000) FROM pg_locks
             WHERE locktype = 'advisory' AND granted AND pid <> pg_backend_pid()
               AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
            """
        )

        assert not await session.is_held()
        async with postgres_store.leader_lock("sweep").try_hold() as next_holder:
            assert next_holder is not None


async def test_it_takes_no_connection_of_the_pool(postgres_store):
    pool = postgres_store.pool
    busy = pool.get_size() - pool.get_idle_size()

    async with postgres_store.leader_lock("sweep").try_hold():
        assert pool.get_size() - pool.get_idle_size() == busy
