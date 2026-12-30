from __future__ import annotations

import pytest
from services.persistence.user_repo import _hash_token


class _AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeConn:
    def __init__(self, existing: dict | None, retired: set[str] = frozenset(), last_auth: str | None = None):
        self.existing = existing
        self.last_auth = last_auth
        self.retired = set(retired)
        self.executed: list[tuple[str, tuple]] = []

    def transaction(self):
        return _AsyncContext(self)

    async def fetchrow(self, query: str, *params):
        if "SELECT id, token FROM users WHERE id = 1" in query:
            return self.existing
        return None

    async def fetchval(self, query: str, *params):
        if "FROM last_auth_token" in query:
            return self.last_auth
        assert "retired_admin_tokens" in query
        return params[0] in self.retired

    async def fetch(self, query: str, *params):
        self.executed.append((query, params))
        return []

    async def execute(self, query: str, *params):
        self.executed.append((query, params))
        return "UPDATE 1"


class _FakePool:
    def __init__(self, existing: dict | None, retired: set[str] = frozenset(), last_auth: str | None = None):
        self.conn = _FakeConn(existing, retired, last_auth)

    def acquire(self):
        return _AsyncContext(self.conn)


@pytest.mark.asyncio
async def test_first_call_creates_admin_with_provided_token():
    from services.persistence.user_repo import PgUserRepository

    pool = _FakePool(existing=None)
    repo = PgUserRepository(pool_getter=lambda: pool)

    assert await repo.ensure_admin_user("or-static-token") == "or-static-token"
    assert any(
        "INSERT INTO users" in query and params == (_hash_token("or-static-token"),)
        for query, params in pool.conn.executed
    )


@pytest.mark.asyncio
async def test_restart_with_no_auth_token_preserves_existing_token():
    from services.persistence.user_repo import PgUserRepository

    pool = _FakePool(existing={"id": 1, "token": _hash_token("or-rotated")})
    repo = PgUserRepository(pool_getter=lambda: pool)

    assert await repo.ensure_admin_user("") == ""
    assert any("UPDATE users SET is_admin = TRUE WHERE id = 1" in query for query, _ in pool.conn.executed)
    assert not any("token =" in query for query, _ in pool.conn.executed)


@pytest.mark.asyncio
async def test_restart_with_auth_token_syncs_db_to_env():
    from services.persistence.user_repo import PgUserRepository

    pool = _FakePool(existing={"id": 1, "token": _hash_token("or-old")})
    repo = PgUserRepository(pool_getter=lambda: pool)

    assert await repo.ensure_admin_user("or-new") == "or-new"
    assert any(
        "UPDATE users SET is_admin = TRUE, token = $1 WHERE id = 1" in query and params == (_hash_token("or-new"),)
        for query, params in pool.conn.executed
    )
    # A managed account holding the same hash loses it first, before the
    # admin's write would hit the unique index (#1153).
    clear, sync = (i for i, (query, _) in enumerate(pool.conn.executed) if "token" in query and "UPDATE users" in query)
    assert "managed_by_config" in pool.conn.executed[clear][0] and clear < sync
    # The token it replaces is retired, so no later startup writes it back.
    assert any(
        "INSERT INTO retired_admin_tokens" in query and params == (_hash_token("or-old"),)
        for query, params in pool.conn.executed
    )


@pytest.mark.asyncio
async def test_a_new_auth_token_retires_the_regenerated_token_and_the_previous_auth_token():
    from services.persistence.user_repo import PgUserRepository

    pool = _FakePool(existing={"id": 1, "token": _hash_token("or-regenerated")}, last_auth=_hash_token("or-old"))
    repo = PgUserRepository(pool_getter=lambda: pool)

    assert await repo.ensure_admin_user("or-new") == "or-new"
    retired = {params[0] for query, params in pool.conn.executed if "INSERT INTO retired_admin_tokens" in query}
    assert retired == {_hash_token("or-regenerated"), _hash_token("or-old")}


@pytest.mark.asyncio
async def test_restart_with_a_retired_auth_token_keeps_the_stored_token():
    """A process still holding the previous AUTH_TOKEN (an old pod in a rolling
    update) starts after the rotation: the new token stays."""
    from services.persistence.user_repo import PgUserRepository

    pool = _FakePool(existing={"id": 1, "token": _hash_token("or-new")}, retired={_hash_token("or-old")})
    repo = PgUserRepository(pool_getter=lambda: pool)

    assert await repo.ensure_admin_user("or-old") == ""
    assert any("UPDATE users SET is_admin = TRUE WHERE id = 1" in query for query, _ in pool.conn.executed)
    assert not any("token =" in query or "_token" in query for query, _ in pool.conn.executed)


@pytest.mark.asyncio
async def test_restart_with_the_stored_auth_token_retires_nothing():
    from services.persistence.user_repo import PgUserRepository

    pool = _FakePool(existing={"id": 1, "token": _hash_token("or-same")})
    repo = PgUserRepository(pool_getter=lambda: pool)

    assert await repo.ensure_admin_user("or-same") == "or-same"
    assert not any("INSERT INTO retired_admin_tokens" in query for query, _ in pool.conn.executed)


@pytest.mark.asyncio
async def test_a_missing_admin_row_is_created_with_a_retired_auth_token():
    """The row was deleted by hand: a generated token, which nobody would learn,
    would lock the admin out."""
    from services.persistence.user_repo import PgUserRepository

    pool = _FakePool(existing=None, retired={_hash_token("or-old")})
    repo = PgUserRepository(pool_getter=lambda: pool)

    assert await repo.ensure_admin_user("or-old") == "or-old"
    assert any(
        "INSERT INTO users" in query and params == (_hash_token("or-old"),) for query, params in pool.conn.executed
    )
