"""``PgUserRepository.ensure_seed_users`` against a real Postgres (#1153)."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio
from core.config.auth import SeedUserConfig
from core.models.user import OIDCSession, User
from core.utils.exceptions import PostgresError
from loguru import logger
from services.auth.session_tokens import hash_session_token
from services.orchestrators.auth_service import AuthService, OIDCFlowError
from services.persistence.user_repo import _hash_token
from services.storage.postgres_store import PostgresStore

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

ADMIN_TOKEN = "admin-token-0123456789"
TOKEN_A = "svc-a-token-0123456789abcdef"
TOKEN_A2 = "svc-a-token-rotated-fedcba9876"
TOKEN_B = "svc-b-token-0123456789abcdef"

_WAITING_BACKENDS_SQL = """
SELECT count(DISTINCT pid) FROM pg_locks
WHERE NOT granted AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""


def _seed(external_user_id: str = "svc-a", token_env: str = "SVC_A_TOKEN", **overrides) -> SeedUserConfig:
    fields = {
        "external_user_id": external_user_id,
        "display_name": external_user_id,
        "token_env": token_env,
        "partitions": [{"name": "twake", "role": "editor"}],
    }
    fields.update(overrides)
    return SeedUserConfig(**fields)


@pytest_asyncio.fixture(autouse=True, loop_scope="session")
async def _admin(postgres_store: PostgresStore):
    """Startup order: the admin bootstrap owns users.id = 1 before seeding runs."""
    await postgres_store.user_repo.ensure_admin_user(ADMIN_TOKEN)


@pytest.fixture
def logs():
    records: list[str] = []
    sink = logger.add(lambda message: records.append(str(message) + repr(message.record["extra"])), level="DEBUG")
    yield records
    logger.remove(sink)


async def _row(store: PostgresStore, external_user_id: str):
    return await store.pool.fetchrow("SELECT * FROM users WHERE external_user_id = $1", external_user_id)


async def _memberships(store: PostgresStore, user_id: int) -> dict[str, str]:
    rows = await store.pool.fetch(
        "SELECT partition_name, role FROM partition_memberships WHERE user_id = $1",
        user_id,
    )
    return {r["partition_name"]: r["role"] for r in rows}


async def _partitions(store: PostgresStore, *names: str) -> None:
    for name in names:
        await store.pool.execute("INSERT INTO partitions (partition, created_at) VALUES ($1, NOW())", name)


def _auth_service(store: PostgresStore, **oidc) -> AuthService:
    from core.config.auth import OIDCConfig

    return AuthService(
        user_repo=store.user_repo,
        oidc_session_repo=store.oidc_session_repo,
        membership_repo=store.membership_repo,
        oidc_client=None,
        config=OIDCConfig(**oidc),
    )


async def _oidc_session(store: PostgresStore, user_id: int, sub: str) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    await store.oidc_session_repo.create_session(
        OIDCSession(
            session_token_hash=_hash_token(f"session-{user_id}-{sub}"),
            user_id=user_id,
            sub=sub,
            access_token_expires_at=now + timedelta(hours=1),
            session_expires_at=now + timedelta(days=1),
            created_at=now,
        )
    )


async def _session_count(store: PostgresStore, user_id: int) -> int:
    return await store.pool.fetchval("SELECT count(*) FROM oidc_sessions WHERE user_id = $1", user_id)


class TestCreateAndRotate:
    async def test_creates_a_managed_account_with_its_memberships(self, postgres_store: PostgresStore):
        await _partitions(postgres_store, "twake")
        outcome = await postgres_store.user_repo.ensure_seed_users([_seed()], env={"SVC_A_TOKEN": TOKEN_A})

        assert outcome == {"svc-a": "created"}
        row = await _row(postgres_store, "svc-a")
        assert row["managed_by_config"] is True
        assert row["is_admin"] is False
        assert row["token"] == _hash_token(TOKEN_A)
        assert await _memberships(postgres_store, row["id"]) == {"twake": "editor"}
        user = await _auth_service(postgres_store).get_user_by_token_for_request(TOKEN_A)
        assert user is not None and user["id"] == row["id"]

    async def test_rotation_rewrites_the_hash(self, postgres_store: PostgresStore):
        await _partitions(postgres_store, "twake")
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed()], env={"SVC_A_TOKEN": TOKEN_A})
        outcome = await repo.ensure_seed_users(
            [_seed(display_name="renamed", is_admin=True)], env={"SVC_A_TOKEN": TOKEN_A2}
        )

        assert outcome == {"svc-a": "updated"}
        assert await repo.get_user_by_token(_hash_token(TOKEN_A)) is None
        rotated = await repo.get_user_by_token(_hash_token(TOKEN_A2))
        assert rotated is not None
        assert rotated.display_name == "renamed"
        assert rotated.is_admin is True

    async def test_admin_seed_is_warned(self, postgres_store: PostgresStore, logs):
        await postgres_store.user_repo.ensure_seed_users(
            [_seed(is_admin=True, partitions=[])], env={"SVC_A_TOKEN": TOKEN_A}
        )
        assert any("admin rights" in line for line in logs)

    async def test_two_entries_can_swap_tokens(self, postgres_store: PostgresStore):
        """Each new token is the other row's until both are written: clearing the
        replaced tokens first lets the swap land in one run."""
        repo = postgres_store.user_repo
        auth = _auth_service(postgres_store)
        seeds = [_seed(is_admin=True, partitions=[]), _seed("svc-b", "SVC_B_TOKEN", partitions=[])]
        await repo.ensure_seed_users(seeds, env={"SVC_A_TOKEN": TOKEN_A, "SVC_B_TOKEN": TOKEN_B})

        outcome = await repo.ensure_seed_users(seeds, env={"SVC_A_TOKEN": TOKEN_B, "SVC_B_TOKEN": TOKEN_A})

        assert outcome == {"svc-a": "updated", "svc-b": "updated"}
        assert (await auth.get_user_by_token_for_request(TOKEN_B))["external_user_id"] == "svc-a"
        assert (await auth.get_user_by_token_for_request(TOKEN_A))["external_user_id"] == "svc-b"

    @pytest.mark.parametrize("order", ["a-first", "b-first"])
    async def test_a_token_handed_down_to_another_entry_lands_in_one_run(self, postgres_store: PostgresStore, order):
        repo = postgres_store.user_repo
        auth = _auth_service(postgres_store)
        seeds = [_seed(partitions=[]), _seed("svc-b", "SVC_B_TOKEN", partitions=[])]
        await repo.ensure_seed_users(seeds, env={"SVC_A_TOKEN": TOKEN_A, "SVC_B_TOKEN": TOKEN_B})
        if order == "b-first":
            seeds.reverse()

        outcome = await repo.ensure_seed_users(seeds, env={"SVC_A_TOKEN": TOKEN_A2, "SVC_B_TOKEN": TOKEN_A})

        assert outcome == {"svc-a": "updated", "svc-b": "updated"}
        assert (await auth.get_user_by_token_for_request(TOKEN_A2))["external_user_id"] == "svc-a"
        assert (await auth.get_user_by_token_for_request(TOKEN_A))["external_user_id"] == "svc-b"
        assert await auth.get_user_by_token_for_request(TOKEN_B) is None

    async def test_concurrent_runs_converge(self, postgres_store: PostgresStore):
        await _partitions(postgres_store, "twake")
        repo = postgres_store.user_repo
        env = {"SVC_A_TOKEN": TOKEN_A}
        results = await asyncio.gather(*(repo.ensure_seed_users([_seed()], env=env) for _ in range(3)))

        assert sorted(r["svc-a"] for r in results) == ["created", "updated", "updated"]
        assert await postgres_store.pool.fetchval("SELECT count(*) FROM users WHERE external_user_id = 'svc-a'") == 1


class TestEnvUnset:
    async def test_existing_account_keeps_its_token(self, postgres_store: PostgresStore, logs):
        await _partitions(postgres_store, "twake")
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed()], env={"SVC_A_TOKEN": TOKEN_A})
        outcome = await repo.ensure_seed_users([_seed(display_name="changed", partitions=[])], env={})

        assert outcome == {"svc-a": "untouched"}
        row = await _row(postgres_store, "svc-a")
        assert row["token"] == _hash_token(TOKEN_A)
        assert row["display_name"] == "svc-a"
        assert await _memberships(postgres_store, row["id"]) == {"twake": "editor"}
        assert any("unset" in line for line in logs)

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            pytest.param({}, "untouched", id="env-unset"),
            pytest.param({"SVC_A_TOKEN": "weak-tk1"}, "skipped", id="token-refused"),
        ],
    )
    async def test_rights_taken_away_apply_without_a_usable_token(self, postgres_store: PostgresStore, env, expected):
        """A compromised account demoted in the config while its Secret is
        missing (or its new value refused) must not keep its rights."""
        await _partitions(postgres_store, "twake")
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(is_admin=True)], env={"SVC_A_TOKEN": TOKEN_A})

        outcome = await repo.ensure_seed_users([_seed(partitions=[{"name": "twake", "role": "viewer"}])], env=env)

        assert outcome == {"svc-a": expected}
        row = await _row(postgres_store, "svc-a")
        assert row["is_admin"] is False
        assert await _memberships(postgres_store, row["id"]) == {"twake": "viewer"}
        assert row["token"] == _hash_token(TOKEN_A)

    async def test_new_account_is_not_created(self, postgres_store: PostgresStore):
        outcome = await postgres_store.user_repo.ensure_seed_users([_seed()], env={"SVC_A_TOKEN": "  "})

        assert outcome == {"svc-a": "skipped"}
        assert await _row(postgres_store, "svc-a") is None


class TestNeverTakesOver:
    async def test_unmanaged_account_with_the_same_external_id_is_skipped(self, postgres_store: PostgresStore, logs):
        await _partitions(postgres_store, "twake")
        # The shape an OIDC login leaves: external_user_id = sub, no token.
        oidc_user = await postgres_store.user_repo.create_user(User(display_name="Alice", external_user_id="svc-a"))
        outcome = await postgres_store.user_repo.ensure_seed_users([_seed()], env={"SVC_A_TOKEN": TOKEN_A})

        assert outcome == {"svc-a": "skipped"}
        row = await _row(postgres_store, "svc-a")
        assert row["id"] == oidc_user.id
        assert row["token"] is None
        assert row["managed_by_config"] is False
        assert await _memberships(postgres_store, row["id"]) == {}
        assert any("already exists" in line for line in logs)

    async def test_admin_row_is_never_touched(self, postgres_store: PostgresStore):
        repo = postgres_store.user_repo
        await postgres_store.pool.execute("UPDATE users SET external_user_id = 'svc-a' WHERE id = 1")
        await postgres_store.pool.execute("UPDATE users SET managed_by_config = TRUE WHERE id = 1")

        outcome = await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        assert outcome == {"svc-a": "skipped"}
        # Nor revoked when the config no longer lists it.
        await repo.ensure_seed_users([], env={})
        admin = await postgres_store.pool.fetchrow("SELECT token, is_admin FROM users WHERE id = 1")
        assert admin["token"] == _hash_token(ADMIN_TOKEN)
        assert admin["is_admin"] is True

    async def test_a_rotation_to_a_token_held_by_another_account_keeps_the_previous_one(
        self, postgres_store: PostgresStore
    ):
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        other = await repo.create_user(User(display_name="Bob"))
        await postgres_store.pool.execute("UPDATE users SET token = $1 WHERE id = $2", _hash_token(TOKEN_B), other.id)

        outcome = await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_B})

        assert outcome == {"svc-a": "skipped"}
        assert (await _row(postgres_store, "svc-a"))["token"] == _hash_token(TOKEN_A)
        assert (await repo.get_user(other.id)).id == other.id
        assert await postgres_store.pool.fetchval("SELECT token FROM users WHERE id = $1", other.id) == _hash_token(
            TOKEN_B
        )

    async def test_token_already_held_by_another_account_is_skipped(self, postgres_store: PostgresStore):
        repo = postgres_store.user_repo
        other = await repo.create_user(User(display_name="Bob"))
        await postgres_store.pool.execute("UPDATE users SET token = $1 WHERE id = $2", _hash_token(TOKEN_A), other.id)

        outcome = await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        assert outcome == {"svc-a": "skipped"}
        assert await _row(postgres_store, "svc-a") is None


class TestAdminFirst:
    async def test_nothing_is_seeded_before_the_admin_exists(self, postgres_store: PostgresStore):
        await postgres_store.pool.execute("DELETE FROM users WHERE id = 1")
        outcome = await postgres_store.user_repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})

        assert outcome == {"svc-a": "skipped"}
        assert await postgres_store.pool.fetchval("SELECT count(*) FROM users") == 0

    async def test_nothing_is_touched_before_the_admin_exists(self, postgres_store: PostgresStore):
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        a = await _row(postgres_store, "svc-a")
        await _oidc_session(postgres_store, a["id"], "svc-a")
        await postgres_store.pool.execute("DELETE FROM users WHERE id = 1")

        outcome = await repo.ensure_seed_users([], env={})

        assert outcome == {}
        assert await _session_count(postgres_store, a["id"]) == 1
        assert (await _row(postgres_store, "svc-a"))["token"] == _hash_token(TOKEN_A)


class TestTokenChecks:
    async def test_duplicate_token_rejects_both_entries(self, postgres_store: PostgresStore, logs):
        seeds = [_seed(partitions=[]), _seed("svc-b", "SVC_B_TOKEN", partitions=[])]
        outcome = await postgres_store.user_repo.ensure_seed_users(
            seeds, env={"SVC_A_TOKEN": TOKEN_A, "SVC_B_TOKEN": TOKEN_A}
        )

        assert outcome == {"svc-a": "skipped", "svc-b": "skipped"}
        assert await postgres_store.pool.fetchval("SELECT count(*) FROM users WHERE id <> 1") == 0
        assert any("shared by several seed users" in line for line in logs)

    async def test_admin_token_is_rejected(self, postgres_store: PostgresStore):
        outcome = await postgres_store.user_repo.ensure_seed_users(
            [_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A, "AUTH_TOKEN": TOKEN_A}
        )
        assert outcome == {"svc-a": "skipped"}

    @pytest.mark.parametrize("weak", ["weak-tk1", "or-openrag-1234"])
    async def test_weak_token_is_rejected(self, postgres_store: PostgresStore, weak):
        outcome = await postgres_store.user_repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": weak})
        assert outcome == {"svc-a": "skipped"}

    async def test_allow_insecure_secrets_accepts_a_weak_token(self, postgres_store: PostgresStore):
        outcome = await postgres_store.user_repo.ensure_seed_users(
            [_seed(partitions=[])], env={"SVC_A_TOKEN": "weak-tk1", "ALLOW_INSECURE_SECRETS": "true"}
        )
        assert outcome == {"svc-a": "created"}

    async def test_a_skipped_entry_does_not_block_the_others(self, postgres_store: PostgresStore):
        seeds = [_seed(partitions=[]), _seed("svc-b", "SVC_B_TOKEN", partitions=[])]
        outcome = await postgres_store.user_repo.ensure_seed_users(
            seeds, env={"SVC_A_TOKEN": "weak-tk1", "SVC_B_TOKEN": TOKEN_B}
        )
        assert outcome == {"svc-a": "skipped", "svc-b": "created"}

    async def test_no_log_line_carries_a_token_or_its_hash(self, postgres_store: PostgresStore, logs):
        await _partitions(postgres_store, "twake")
        repo = postgres_store.user_repo
        other = await repo.create_user(User(display_name="Bob"))
        await postgres_store.pool.execute("UPDATE users SET token = $1 WHERE id = $2", _hash_token(TOKEN_B), other.id)
        seeds = [
            _seed(is_admin=True, partitions=[{"name": "twake", "role": "owner"}, {"name": "gone", "role": "viewer"}]),
            _seed("svc-b", "SVC_B_TOKEN"),
            _seed("svc-c", "SVC_C_TOKEN"),
            _seed("svc-d", "SVC_D_TOKEN"),
        ]
        env = {"SVC_A_TOKEN": TOKEN_A, "SVC_B_TOKEN": TOKEN_B, "SVC_C_TOKEN": "weak-tk1", "AUTH_TOKEN": TOKEN_A2}
        env["SVC_D_TOKEN"] = TOKEN_A2
        await repo.ensure_seed_users(seeds, env=env)
        await repo.ensure_seed_users([], env={})

        assert logs
        joined = "\n".join(logs)
        for secret in (TOKEN_A, TOKEN_A2, TOKEN_B, "weak-tk1"):
            assert secret not in joined
            assert _hash_token(secret) not in joined


class TestMemberships:
    async def test_listed_roles_are_updated_and_unlisted_memberships_kept(self, postgres_store: PostgresStore):
        await _partitions(postgres_store, "twake", "drive")
        repo = postgres_store.user_repo
        env = {"SVC_A_TOKEN": TOKEN_A}
        both = [{"name": "twake", "role": "editor"}, {"name": "drive", "role": "viewer"}]
        await repo.ensure_seed_users([_seed(partitions=both)], env=env)
        await repo.ensure_seed_users([_seed(partitions=[{"name": "twake", "role": "owner"}])], env=env)

        row = await _row(postgres_store, "svc-a")
        assert await _memberships(postgres_store, row["id"]) == {"twake": "owner", "drive": "viewer"}

    async def test_a_partition_the_account_created_keeps_its_owner(self, postgres_store: PostgresStore):
        """The creator of a partition becomes its owner; the next boot must not drop that row."""
        await _partitions(postgres_store, "twake")
        repo = postgres_store.user_repo
        env = {"SVC_A_TOKEN": TOKEN_A}
        await repo.ensure_seed_users([_seed()], env=env)
        row = await _row(postgres_store, "svc-a")
        await postgres_store.partition_repo.create_partition("svc-owned", user_id=row["id"])

        await repo.ensure_seed_users([_seed()], env=env)

        assert await _memberships(postgres_store, row["id"]) == {"twake": "editor", "svc-owned": "owner"}

    async def test_a_listed_partition_the_account_owns_alone_keeps_its_owner(self, postgres_store: PostgresStore, logs):
        """user_auth.md's example: twake is listed before it exists, then the
        account creates it through the API and becomes its owner."""
        repo = postgres_store.user_repo
        env = {"SVC_A_TOKEN": TOKEN_A}
        await repo.ensure_seed_users([_seed()], env=env)
        row = await _row(postgres_store, "svc-a")
        await postgres_store.partition_repo.create_partition("twake", user_id=row["id"])

        await repo.ensure_seed_users([_seed()], env=env)

        assert await _memberships(postgres_store, row["id"]) == {"twake": "owner"}
        assert any("only owner" in line for line in logs)

    async def test_a_listed_partition_with_another_owner_gets_the_listed_role(self, postgres_store: PostgresStore):
        repo = postgres_store.user_repo
        env = {"SVC_A_TOKEN": TOKEN_A}
        await repo.ensure_seed_users([_seed()], env=env)
        row = await _row(postgres_store, "svc-a")
        await postgres_store.partition_repo.create_partition("twake", user_id=row["id"])
        await postgres_store.pool.execute(
            "INSERT INTO partition_memberships (partition_name, user_id, role, added_at) VALUES ('twake', 1, 'owner', NOW())"
        )

        await repo.ensure_seed_users([_seed()], env=env)

        assert await _memberships(postgres_store, row["id"]) == {"twake": "editor"}
        assert await _memberships(postgres_store, 1) == {"twake": "owner"}

    async def test_missing_partition_is_skipped_not_created(self, postgres_store: PostgresStore, logs):
        await _partitions(postgres_store, "twake")
        partitions = [{"name": "twake", "role": "editor"}, {"name": "nowhere", "role": "viewer"}]
        outcome = await postgres_store.user_repo.ensure_seed_users(
            [_seed(partitions=partitions)], env={"SVC_A_TOKEN": TOKEN_A}
        )

        assert outcome == {"svc-a": "created"}
        row = await _row(postgres_store, "svc-a")
        assert await _memberships(postgres_store, row["id"]) == {"twake": "editor"}
        assert await postgres_store.pool.fetchval("SELECT count(*) FROM partitions WHERE partition = 'nowhere'") == 0
        assert any("does not exist" in line for line in logs)


class TestRemoval:
    async def test_removed_account_is_revoked_not_deleted(self, postgres_store: PostgresStore, logs):
        await _partitions(postgres_store, "twake")
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(is_admin=True)], env={"SVC_A_TOKEN": TOKEN_A})
        row = await _row(postgres_store, "svc-a")
        await postgres_store.partition_repo.create_partition("svc-owned", user_id=row["id"])
        outcome = await repo.ensure_seed_users([], env={"SVC_A_TOKEN": TOKEN_A})

        assert outcome == {"svc-a": "revoked"}
        row = await _row(postgres_store, "svc-a")
        assert row is not None
        assert row["token"] is None
        assert row["is_admin"] is False
        # Memberships stay: the token is gone, and dropping them would orphan
        # the partitions the account owns.
        assert await _memberships(postgres_store, row["id"]) == {"twake": "editor", "svc-owned": "owner"}
        assert any("revoked" in line for line in logs)

    async def test_auth_path_rejects_a_revoked_account(self, postgres_store: PostgresStore):
        repo = postgres_store.user_repo
        auth = _auth_service(postgres_store)
        await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        assert await auth.get_user_by_token_for_request(TOKEN_A) is not None

        await repo.ensure_seed_users([], env={})

        assert await auth.get_user_by_token_for_request(TOKEN_A) is None
        assert await repo.get_user_by_token(hash_session_token(TOKEN_A)) is None

    async def test_relisting_a_revoked_account_restores_it(self, postgres_store: PostgresStore):
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        await repo.ensure_seed_users([], env={})
        outcome = await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A2})

        assert outcome == {"svc-a": "updated"}
        assert await repo.get_user_by_token(_hash_token(TOKEN_A2)) is not None

    async def test_token_moved_from_a_removed_account_to_a_new_one(self, postgres_store: PostgresStore):
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        outcome = await repo.ensure_seed_users(
            [_seed("svc-b", "SVC_B_TOKEN", partitions=[])], env={"SVC_B_TOKEN": TOKEN_A}
        )

        assert outcome == {"svc-a": "revoked", "svc-b": "created"}
        moved = await repo.get_user_by_token(_hash_token(TOKEN_A))
        assert moved is not None and moved.external_user_id == "svc-b"

    async def test_a_managed_account_whose_external_id_was_cleared_is_revoked(self, postgres_store: PostgresStore):
        """``NULL = ANY(...)`` is NULL: such a row must not slip past the revoke query."""
        repo = postgres_store.user_repo
        auth = _auth_service(postgres_store)
        both = [_seed(partitions=[], is_admin=True), _seed("svc-b", "SVC_B_TOKEN", partitions=[])]
        env = {"SVC_A_TOKEN": TOKEN_A, "SVC_B_TOKEN": TOKEN_B}
        await repo.ensure_seed_users(both, env=env)
        cleared_id = (await _row(postgres_store, "svc-a"))["id"]
        await postgres_store.pool.execute("UPDATE users SET external_user_id = NULL WHERE id = $1", cleared_id)

        outcome = await repo.ensure_seed_users(both[1:], env=env)

        assert outcome == {f"users.id={cleared_id}": "revoked", "svc-b": "updated"}
        row = await postgres_store.pool.fetchrow("SELECT token, is_admin FROM users WHERE id = $1", cleared_id)
        assert row["token"] is None and row["is_admin"] is False
        assert await auth.get_user_by_token_for_request(TOKEN_A) is None
        # Re-adding the entry works: the old row no longer holds its token.
        outcome = await repo.ensure_seed_users(both, env=env)
        assert outcome["svc-a"] == "created"

    @pytest.mark.parametrize(
        ("env", "with_b"),
        [
            pytest.param({"SVC_A_TOKEN": "weak-tk1"}, False, id="too-short"),
            pytest.param({"SVC_A_TOKEN": "or-openrag-1234"}, False, id="published-default"),
            pytest.param({"SVC_A_TOKEN": ADMIN_TOKEN, "AUTH_TOKEN": ADMIN_TOKEN}, False, id="auth-token"),
            pytest.param({"SVC_A_TOKEN": TOKEN_A2, "SVC_B_TOKEN": TOKEN_A2}, True, id="shared-by-entries"),
        ],
    )
    async def test_a_rotation_refused_for_its_token_keeps_the_previous_one(
        self, postgres_store: PostgresStore, env, with_b
    ):
        """Documented trade-off: a mistake in the new secret does not lock out the
        client still on the old one. Cutting a leaked token goes through
        regenerate_token or removing the entry (user_auth.md)."""
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        seeds = [_seed(partitions=[])] + ([_seed("svc-b", "SVC_B_TOKEN", partitions=[])] if with_b else [])

        outcome = await repo.ensure_seed_users(seeds, env=env)

        assert outcome["svc-a"] == "skipped"
        row = await _row(postgres_store, "svc-a")
        assert row["token"] == _hash_token(TOKEN_A)
        user = await _auth_service(postgres_store).get_user_by_token_for_request(TOKEN_A)
        assert user is not None and user["id"] == row["id"]

    async def test_a_revocation_survives_a_failure_later_in_the_run(self, postgres_store: PostgresStore, monkeypatch):
        """The documented way to cut a leaked token is removing the entry: a lock
        timeout while the remaining entries are applied must not undo it."""
        repo = postgres_store.user_repo
        auth = _auth_service(postgres_store)
        seeds = [_seed(is_admin=True, partitions=[]), _seed("svc-b", "SVC_B_TOKEN", partitions=[])]
        await repo.ensure_seed_users(seeds, env={"SVC_A_TOKEN": TOKEN_A, "SVC_B_TOKEN": TOKEN_B})

        async def timeout(*args, **kwargs):
            raise asyncpg.exceptions.LockNotAvailableError("lock timeout")

        monkeypatch.setattr(repo, "_apply_seed_user", timeout)
        # Translated by the repository (the adapter audit, #1574): a lock timeout is
        # a transient PostgresError, the driver's error kept as its cause.
        with pytest.raises(PostgresError) as raised:
            await repo.ensure_seed_users(seeds[1:], env={"SVC_B_TOKEN": TOKEN_A2})
        assert isinstance(raised.value.__cause__, asyncpg.exceptions.LockNotAvailableError)

        assert await auth.get_user_by_token_for_request(TOKEN_A) is None
        assert (await _row(postgres_store, "svc-a"))["is_admin"] is False
        # The token svc-b is rotating away from is cut too; the new one was never written.
        assert await auth.get_user_by_token_for_request(TOKEN_B) is None
        assert await auth.get_user_by_token_for_request(TOKEN_A2) is None

    async def test_a_removed_account_is_revoked_again_at_every_startup(self, postgres_store: PostgresStore):
        """It stays managed, so a token set through the API does not outlive the
        next boot (the API refuses to regenerate it, see UserService)."""
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        await repo.ensure_seed_users([], env={})
        row = await _row(postgres_store, "svc-a")
        await postgres_store.pool.execute(
            "UPDATE users SET token = $1, is_admin = TRUE WHERE id = $2", _hash_token(TOKEN_A2), row["id"]
        )

        assert await repo.ensure_seed_users([], env={}) == {"svc-a": "revoked"}

        row = await _row(postgres_store, "svc-a")
        assert row["token"] is None and row["is_admin"] is False and row["managed_by_config"] is True


class TestAdminToken:
    async def test_auth_token_taken_from_a_managed_account_does_not_block_the_boot(
        self, postgres_store: PostgresStore, logs
    ):
        """Both read from one OpenBao key by mistake: AUTH_TOKEN wins, as it does
        in _resolve_seed_tokens, instead of the unique index keeping the API at 503."""
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})

        assert await repo.ensure_admin_user(TOKEN_A) == TOKEN_A

        admin = await postgres_store.pool.fetchrow("SELECT token, is_admin FROM users WHERE id = 1")
        assert admin["token"] == _hash_token(TOKEN_A) and admin["is_admin"] is True
        assert (await _row(postgres_store, "svc-a"))["token"] is None
        assert any("AUTH_TOKEN is also the token of a managed account" in line for line in logs)
        # Seeding then refuses that entry's token, so the admin keeps it.
        outcome = await repo.ensure_seed_users(
            [_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A, "AUTH_TOKEN": TOKEN_A}
        )
        assert outcome == {"svc-a": "skipped"}
        assert (await _auth_service(postgres_store).get_user_by_token_for_request(TOKEN_A))["id"] == 1

    async def test_a_process_with_the_previous_auth_token_does_not_undo_a_rotation(
        self, postgres_store: PostgresStore, logs
    ):
        """A rolling update: a pod with the new value starts, then one still holding
        the old value starts later. The new token stays the admin's."""
        repo = postgres_store.user_repo
        auth = _auth_service(postgres_store)

        assert await repo.ensure_admin_user(TOKEN_A) == TOKEN_A
        assert await repo.ensure_admin_user(ADMIN_TOKEN) == ""

        assert (await auth.get_user_by_token_for_request(TOKEN_A))["id"] == 1
        assert await auth.get_user_by_token_for_request(ADMIN_TOKEN) is None
        assert any("was the admin token before and has been replaced" in line for line in logs)
        assert not any(ADMIN_TOKEN in line or _hash_token(ADMIN_TOKEN) in line for line in logs)

        # A value never used before still rotates it, and restarting with the
        # current value changes nothing.
        assert await repo.ensure_admin_user(TOKEN_B) == TOKEN_B
        assert await repo.ensure_admin_user(TOKEN_B) == TOKEN_B
        assert await repo.ensure_admin_user(TOKEN_A) == ""
        assert (await auth.get_user_by_token_for_request(TOKEN_B))["id"] == 1

    async def test_processes_starting_together_on_an_empty_database_all_boot(self, postgres_store: PostgresStore):
        """No admin row to lock yet: they still apply their values one at a time,
        instead of all inserting id 1 and failing on the primary key."""
        await postgres_store.pool.execute("DELETE FROM users WHERE id = 1")
        tokens = [ADMIN_TOKEN, TOKEN_A, TOKEN_B]

        # The group is the outer context: if the wait times out, the lock is
        # released, then the boots are cancelled and awaited.
        async with asyncio.TaskGroup() as group, postgres_store.pool.acquire() as conn:
            # SHARE lets every process read the empty table and holds back their
            # inserts, so they overlap whatever the timing.
            async with conn.transaction():
                await conn.execute("LOCK TABLE users IN SHARE MODE")
                boots = [group.create_task(postgres_store.user_repo.ensure_admin_user(token)) for token in tokens]
                async with asyncio.timeout(10):
                    while await conn.fetchval(_WAITING_BACKENDS_SQL) < len(tokens):
                        await asyncio.sleep(0.01)

        assert sorted(boot.result() for boot in boots) == sorted(tokens)
        stored = await postgres_store.pool.fetchval("SELECT token FROM users WHERE id = 1")
        retired = await postgres_store.pool.fetch("SELECT token_hash FROM retired_admin_tokens")
        assert {stored, *(row["token_hash"] for row in retired)} == {_hash_token(token) for token in tokens}
        assert len(retired) == 2

    async def test_regenerating_before_a_rotation_does_not_let_the_old_auth_token_back(
        self, postgres_store: PostgresStore
    ):
        """The answer to a leak: regenerate to cut the token at once, then rotate
        the secret. An old pod restarting with the leaked value changes nothing."""
        repo = postgres_store.user_repo
        auth = _auth_service(postgres_store)
        regenerated = (await repo.regenerate_user_token(1))["token"]

        assert await repo.ensure_admin_user(TOKEN_A) == TOKEN_A
        assert await repo.ensure_admin_user(ADMIN_TOKEN) == ""
        assert await repo.ensure_admin_user(TOKEN_A) == TOKEN_A

        assert (await auth.get_user_by_token_for_request(TOKEN_A))["id"] == 1
        assert await auth.get_user_by_token_for_request(ADMIN_TOKEN) is None
        assert await auth.get_user_by_token_for_request(regenerated) is None

    async def test_regenerating_between_two_rotations_does_not_let_the_middle_auth_token_back(
        self, postgres_store: PostgresStore
    ):
        """Each rotation records its AUTH_TOKEN as the last one written, not only
        the first: the second rotation retires the value of the first."""
        repo = postgres_store.user_repo
        auth = _auth_service(postgres_store)
        assert await repo.ensure_admin_user(TOKEN_A) == TOKEN_A
        await repo.regenerate_user_token(1)

        assert await repo.ensure_admin_user(TOKEN_B) == TOKEN_B
        assert await repo.ensure_admin_user(TOKEN_A) == ""

        assert (await auth.get_user_by_token_for_request(TOKEN_B))["id"] == 1
        assert await auth.get_user_by_token_for_request(TOKEN_A) is None

    async def test_deleting_the_retired_hash_undoes_a_rotation(self, postgres_store: PostgresStore):
        """The way back upgrading.md gives, with the hash computed outside OpenRAG."""
        repo = postgres_store.user_repo
        await repo.ensure_admin_user(TOKEN_A)
        await postgres_store.pool.execute(
            "DELETE FROM retired_admin_tokens WHERE token_hash = $1", hashlib.sha256(ADMIN_TOKEN.encode()).hexdigest()
        )

        assert await repo.ensure_admin_user(ADMIN_TOKEN) == ADMIN_TOKEN
        assert await repo.ensure_admin_user(TOKEN_A) == ""

    async def test_auth_token_still_overrides_a_regenerated_admin_token(self, postgres_store: PostgresStore):
        """regenerate_token does not retire the token it replaces: the operator's
        AUTH_TOKEN is written back at the next startup, as before."""
        repo = postgres_store.user_repo
        regenerated = (await repo.regenerate_user_token(1))["token"]

        assert await repo.ensure_admin_user(ADMIN_TOKEN) == ADMIN_TOKEN

        auth = _auth_service(postgres_store)
        assert (await auth.get_user_by_token_for_request(ADMIN_TOKEN))["id"] == 1
        assert await auth.get_user_by_token_for_request(regenerated) is None

    async def test_an_unmanaged_account_is_never_cleared(self, postgres_store: PostgresStore):
        repo = postgres_store.user_repo
        other = await repo.create_user(User(display_name="Bob"))
        await postgres_store.pool.execute("UPDATE users SET token = $1 WHERE id = $2", _hash_token(TOKEN_A), other.id)

        with pytest.raises(asyncpg.exceptions.UniqueViolationError):
            await repo.ensure_admin_user(TOKEN_A)

        assert await postgres_store.pool.fetchval("SELECT token FROM users WHERE id = $1", other.id) == _hash_token(
            TOKEN_A
        )


class TestOidcLogin:
    async def test_the_managed_flag_reaches_the_domain_model(self, postgres_store: PostgresStore):
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(partitions=[])], env={"SVC_A_TOKEN": TOKEN_A})
        unmanaged = await repo.create_user(User(display_name="Alice", external_user_id="kc-alice"))

        assert (await repo.get_user_by_external_id("svc-a")).managed_by_config is True
        assert (await repo.get_user(unmanaged.id)).managed_by_config is False

    async def test_a_matching_sub_cannot_log_in_as_a_managed_account(self, postgres_store: PostgresStore):
        await _partitions(postgres_store, "twake")
        repo = postgres_store.user_repo
        await repo.ensure_seed_users([_seed(is_admin=True)], env={"SVC_A_TOKEN": TOKEN_A})
        before = await _row(postgres_store, "svc-a")
        auth = _auth_service(postgres_store, auto_provision_login=True)

        with pytest.raises(OIDCFlowError) as ei:
            await auth._resolve_user("svc-a", {"sub": "svc-a", "name": "Mallory", "email": "m@evil.io"})

        assert ei.value.status_code == 403
        after = await _row(postgres_store, "svc-a")
        assert dict(after) == dict(before)
        assert await _memberships(postgres_store, after["id"]) == {"twake": "editor"}

    async def test_seeding_ends_oidc_sessions_of_managed_accounts(self, postgres_store: PostgresStore, logs):
        repo = postgres_store.user_repo
        env = {"SVC_A_TOKEN": TOKEN_A, "SVC_B_TOKEN": TOKEN_B}
        await repo.ensure_seed_users([_seed(partitions=[]), _seed("svc-b", "SVC_B_TOKEN", partitions=[])], env=env)
        a = await _row(postgres_store, "svc-a")
        b = await _row(postgres_store, "svc-b")
        alice = await repo.create_user(User(display_name="Alice", external_user_id="kc-alice"))
        # Sessions a login before the fix could have opened on the managed rows.
        for user_id, sub in ((a["id"], "svc-a"), (b["id"], "svc-b"), (alice.id, "kc-alice"), (1, "kc-admin")):
            await _oidc_session(postgres_store, user_id, sub)

        # svc-a stays listed (updated), svc-b is removed (revoked).
        await repo.ensure_seed_users([_seed(partitions=[])], env=env)

        assert await _session_count(postgres_store, a["id"]) == 0
        assert await _session_count(postgres_store, b["id"]) == 0
        assert await _session_count(postgres_store, alice.id) == 1
        assert await _session_count(postgres_store, 1) == 1
        assert any("OIDC sessions" in line for line in logs)


class TestEmptyList:
    async def test_an_empty_list_without_managed_rows_is_a_silent_no_op(self, postgres_store: PostgresStore, logs):
        await postgres_store.user_repo.create_user(User(display_name="Alice", external_user_id="kc-alice"))

        assert await postgres_store.user_repo.ensure_seed_users([], env={}) == {}
        assert logs == []


async def _wait_until_blocked_by(store: PostgresStore, pid: int, task: asyncio.Task) -> None:
    """Return once some backend waits on a lock held by ``pid``; fail if ``task`` ends first."""
    for _ in range(1000):
        if task.done():
            task.result()
            raise AssertionError("seeding finished without waiting on the partition delete")
        if await store.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid)))", pid
        ):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("seeding never waited on the partition delete")


class TestConcurrentPartitionDelete:
    """A partition deleted (``PgPartitionRepository`` path) while seeding runs."""

    ENTRIES = (
        _seed("svc-a", "SVC_A_TOKEN", partitions=[{"name": "doomed", "role": "editor"}]),
        _seed("svc-b", "SVC_B_TOKEN", partitions=[{"name": "kept", "role": "viewer"}]),
    )
    ENV = {"SVC_A_TOKEN": TOKEN_A, "SVC_B_TOKEN": TOKEN_B}

    async def _seed_during_delete(self, store: PostgresStore, before_commit=None) -> dict[str, str]:
        async with store.pool.acquire() as deleter:
            tx = deleter.transaction()
            await tx.start()
            try:
                await deleter.execute("SELECT partition FROM partitions WHERE partition = 'doomed' FOR UPDATE")
                await deleter.execute("DELETE FROM partitions WHERE partition = 'doomed'")
                seeding = asyncio.create_task(store.user_repo.ensure_seed_users(list(self.ENTRIES), env=self.ENV))
                await _wait_until_blocked_by(store, deleter.get_server_pid(), seeding)
                if before_commit is not None:
                    await before_commit(deleter)
            except BaseException:
                await tx.rollback()
                raise
            await tx.commit()
        return await seeding

    async def test_the_other_entries_are_still_seeded(self, postgres_store: PostgresStore, logs):
        await _partitions(postgres_store, "doomed", "kept")

        outcome = await self._seed_during_delete(postgres_store)

        assert outcome == {"svc-a": "created", "svc-b": "created"}
        assert await _memberships(postgres_store, (await _row(postgres_store, "svc-a"))["id"]) == {}
        assert await _memberships(postgres_store, (await _row(postgres_store, "svc-b"))["id"]) == {"kept": "viewer"}
        assert any("does not exist" in line for line in logs)

    async def test_no_deadlock_when_the_delete_decrements_a_seeded_account(self, postgres_store: PostgresStore):
        """The delete path updates ``users.file_count`` of the files' creators while it holds the partition."""
        await _partitions(postgres_store, "doomed", "kept")
        await postgres_store.user_repo.ensure_seed_users(list(self.ENTRIES), env=self.ENV)
        svc_a = (await _row(postgres_store, "svc-a"))["id"]
        await postgres_store.pool.execute("UPDATE users SET file_count = 1 WHERE id = $1", svc_a)

        async def decrement(deleter):
            await deleter.execute("UPDATE users SET file_count = GREATEST(file_count - 1, 0) WHERE id = $1", svc_a)

        outcome = await self._seed_during_delete(postgres_store, before_commit=decrement)

        assert outcome == {"svc-a": "updated", "svc-b": "updated"}
        assert await _memberships(postgres_store, svc_a) == {}
        assert await _memberships(postgres_store, (await _row(postgres_store, "svc-b"))["id"]) == {"kept": "viewer"}
