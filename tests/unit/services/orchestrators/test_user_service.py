"""Unit tests for :class:`UserService` (Phase 8A.2)."""

from __future__ import annotations

import pytest
from core.models.user import User, UserCreate, UserUpdate
from core.utils.exceptions import ConflictError, UserNotFoundError, ValidationError
from services.orchestrators.user_service import UserService


class FakeUserRepo:
    def __init__(self, existing: set[int] | None = None):
        self._existing = existing if existing is not None else set()
        self.events: list[str] = []
        self.created: list[dict] = []
        self.deleted: list[int] = []
        self.regenerated: list[int] = []
        self.regen_results: dict[int, dict] = {}
        self.updated: list[tuple[int, dict]] = []
        self._users: dict[int, User] = {}
        self.indexed_files: dict[int, int] = {}
        self.indexed_file_reads: list[int] = []

    async def user_exists(self, user_id: int) -> bool:
        return user_id in self._existing

    async def count_indexed_files(self, user_id: int) -> int | None:
        self.indexed_file_reads.append(user_id)
        return self.indexed_files.get(user_id)

    async def create_legacy_user(
        self, *, display_name, external_user_id, email, is_admin, file_quota, unfinished_jobs_limit=None
    ):
        rec = {
            "id": 42,
            "display_name": display_name,
            "external_user_id": external_user_id,
            "email": email,
            "token": "or-deadbeef",
            "is_admin": is_admin,
            "file_quota": file_quota,
            "unfinished_jobs_limit": unfinished_jobs_limit,
            "file_count": 0,
        }
        self.created.append(rec)
        return rec

    async def list_users_dict(self):
        return [{"id": 1, "display_name": "Admin"}]

    async def get_user_dict_by_id(self, user_id: int):
        return {"id": user_id, "display_name": "U"}

    async def delete_user(self, user_id: int) -> bool:
        self.deleted.append(user_id)
        return True

    async def regenerate_user_token(self, user_id: int):
        self.events.append("regenerate")
        self.regenerated.append(user_id)
        return self.regen_results.get(user_id)

    async def get_user(self, user_id: int):
        return self._users.get(user_id)

    async def update_user(self, user_id: int, **fields):
        self.events.append("update")
        self.updated.append((user_id, fields))
        user = self._users.get(user_id)
        if user is None:
            return None
        for key, value in fields.items():
            setattr(user, key, value)
        return user


class FakeAuthService:
    def __init__(self, events: list[str] | None = None, *, fail_revoke: bool = False):
        self.events = events
        self.fail_revoke = fail_revoke
        self.revoked_users: list[int] = []

    async def revoke_oidc_sessions_by_user(self, user_id: int) -> int:
        if self.events is not None:
            self.events.append("revoke")
        if self.fail_revoke:
            raise RuntimeError("revocation failed")
        self.revoked_users.append(user_id)
        return 2


class FakePartitionService:
    def __init__(self):
        self.deleted: list[str] = []

    async def delete_partition(self, partition: str) -> None:
        self.deleted.append(partition)


class FakeMembershipRepo:
    def __init__(self, owned: dict[int, list[dict]] | None = None):
        self._owned = owned or {}
        self.assigned: list[tuple[int, str, str]] = []

    async def list_user_partitions_dict(self, user_id: int) -> list[dict]:
        return self._owned.get(user_id, [])

    async def assign_partition(self, assignment):
        self.assigned.append((assignment.user_id, assignment.partition, assignment.role.value))
        return assignment


class FakeJobService:
    def __init__(self, pending: int = 0):
        self._pending = pending
        self.calls: list[int | None] = []

    async def get_user_pending_task_count(self, user_id: int | None) -> int:
        self.calls.append(user_id)
        return self._pending


def _svc(
    repo: FakeUserRepo,
    *,
    auth_service: FakeAuthService | None = None,
    default_quota: int = 10,
    partition_service: FakePartitionService | None = None,
    membership_repo: FakeMembershipRepo | None = None,
    job_service: FakeJobService | None = None,
    seed_user_ids: frozenset[str] = frozenset(),
) -> UserService:
    return UserService(
        user_repo=repo,
        auth_service=auth_service or FakeAuthService(),
        default_file_quota=default_quota,
        partition_service=partition_service or FakePartitionService(),
        membership_repo=membership_repo or FakeMembershipRepo(),
        job_service=job_service or FakeJobService(),
        seed_user_ids=seed_user_ids,
    )


# --------------------------------------------------------------------------- #
# create_user
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_create_user_passes_through_explicit_quota():
    repo = FakeUserRepo()
    svc = _svc(repo, default_quota=10)
    out = await svc.create_user(UserCreate(display_name="Bob", file_quota=3))
    assert out["token"] == "or-deadbeef"
    assert repo.created[0]["file_quota"] == 3


@pytest.mark.asyncio
async def test_create_user_applies_default_quota_when_none_and_default_positive():
    repo = FakeUserRepo()
    svc = _svc(repo, default_quota=7)
    await svc.create_user(UserCreate(display_name="Bob", file_quota=None))
    assert repo.created[0]["file_quota"] == 7


@pytest.mark.asyncio
async def test_create_user_no_default_when_default_not_positive():
    repo = FakeUserRepo()
    svc = _svc(repo, default_quota=-1)
    await svc.create_user(UserCreate(display_name="Bob", file_quota=None))
    assert repo.created[0]["file_quota"] is None


@pytest.mark.asyncio
async def test_create_user_rejects_bad_email():
    svc = _svc(FakeUserRepo())
    with pytest.raises(ValidationError) as ei:
        await svc.create_user(UserCreate(display_name="Bob", email="not-an-email"))
    assert ei.value.status_code == 400
    # The error is logged, so it must not quote what the caller sent.
    assert "not-an-email" not in str(ei.value)


@pytest.mark.asyncio
async def test_create_user_rejects_overlong_display_name():
    svc = _svc(FakeUserRepo())
    with pytest.raises(ValidationError):
        await svc.create_user(UserCreate(display_name="x" * 256))


# --------------------------------------------------------------------------- #
# read / delete / regenerate / update
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_list_users_delegates():
    assert await _svc(FakeUserRepo()).list_users() == [{"id": 1, "display_name": "Admin"}]


@pytest.mark.asyncio
async def test_get_user_missing_raises_404():
    svc = _svc(FakeUserRepo(existing=set()))
    with pytest.raises(UserNotFoundError) as ei:
        await svc.get_user(9)
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_get_user_existing_returns_dict():
    svc = _svc(FakeUserRepo(existing={9}))
    assert await svc.get_user(9) == {"id": 9, "display_name": "U"}


@pytest.mark.asyncio
async def test_delete_user_missing_raises_and_no_repo_call():
    repo = FakeUserRepo(existing=set())
    with pytest.raises(UserNotFoundError):
        await _svc(repo).delete_user(5)
    assert repo.deleted == []


@pytest.mark.asyncio
async def test_delete_user_existing_no_owned_partitions():
    repo = FakeUserRepo(existing={5})
    repo._users[5] = User(id=5, display_name="u")
    ps = FakePartitionService()
    await _svc(repo, partition_service=ps).delete_user(5)
    assert repo.deleted == [5]
    assert ps.deleted == []


@pytest.mark.asyncio
async def test_delete_user_cascades_owned_partitions_first():
    repo = FakeUserRepo(existing={5})
    repo._users[5] = User(id=5, display_name="u")
    ps = FakePartitionService()
    mem = FakeMembershipRepo(
        {
            5: [
                {"partition": "p_owned", "role": "owner"},
                {"partition": "p_viewer", "role": "viewer"},  # not cascaded
            ]
        }
    )
    await _svc(repo, partition_service=ps, membership_repo=mem).delete_user(5)
    assert ps.deleted == ["p_owned"]  # only owner-role partitions
    assert repo.deleted == [5]


@pytest.mark.asyncio
async def test_delete_user_refuses_a_managed_account_still_listed_in_seed_users():
    """Deleting it would cascade its partitions, then the next startup would
    recreate the entry under a new id (#1153)."""
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="svc", external_user_id="svc-a", managed_by_config=True)
    ps = FakePartitionService()
    mem = FakeMembershipRepo({2: [{"partition": "p_owned", "role": "owner"}]})
    svc = _svc(repo, partition_service=ps, membership_repo=mem, seed_user_ids=frozenset({"svc-a"}))

    with pytest.raises(ConflictError, match="remove its entry there"):
        await svc.delete_user(2)

    assert ps.deleted == []
    assert repo.deleted == []


@pytest.mark.asyncio
async def test_delete_user_accepts_a_managed_account_removed_from_seed_users():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="svc", external_user_id="svc-a", managed_by_config=True)
    ps = FakePartitionService()
    mem = FakeMembershipRepo({2: [{"partition": "p_owned", "role": "owner"}]})

    await _svc(repo, partition_service=ps, membership_repo=mem, seed_user_ids=frozenset({"svc-b"})).delete_user(2)

    assert ps.deleted == ["p_owned"]
    assert repo.deleted == [2]


@pytest.mark.asyncio
async def test_delete_user_accepts_an_unmanaged_account_matching_a_seed_entry():
    """Seeding never takes over an unmanaged row, so its deletion is not undone."""
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="svc", external_user_id="svc-a")

    await _svc(repo, seed_user_ids=frozenset({"svc-a"})).delete_user(2)

    assert repo.deleted == [2]


@pytest.mark.asyncio
async def test_delete_user_keeps_the_default_partition_they_own():
    # The default partition cannot be deleted; the user is still removed,
    # their membership in it goes with them and the admin takes it over.
    repo = FakeUserRepo(existing={5})
    repo._users[5] = User(id=5, display_name="u")
    ps = FakePartitionService()
    mem = FakeMembershipRepo(
        {
            5: [
                {"partition": "default", "role": "owner"},
                {"partition": "p_owned", "role": "owner"},
            ]
        }
    )
    await _svc(repo, partition_service=ps, membership_repo=mem).delete_user(5)
    assert ps.deleted == ["p_owned"]
    assert mem.assigned == [(1, "default", "owner")]
    assert repo.deleted == [5]


@pytest.mark.asyncio
async def test_delete_user_owning_default_makes_the_admin_its_owner():
    # Without an owner nobody could manage the default partition's members,
    # so the seeded admin (id 1) takes over ownership.
    repo = FakeUserRepo(existing={5})
    repo._users[5] = User(id=5, display_name="u")
    mem = FakeMembershipRepo({5: [{"partition": "default", "role": "owner"}]})
    await _svc(repo, membership_repo=mem).delete_user(5)
    assert mem.assigned == [(1, "default", "owner")]
    assert repo.deleted == [5]


@pytest.mark.asyncio
async def test_delete_user_not_owning_default_leaves_its_owners_alone():
    repo = FakeUserRepo(existing={5})
    repo._users[5] = User(id=5, display_name="u")
    mem = FakeMembershipRepo(
        {
            5: [
                {"partition": "default", "role": "editor"},
                {"partition": "p_owned", "role": "owner"},
            ]
        }
    )
    await _svc(repo, membership_repo=mem).delete_user(5)
    assert mem.assigned == []


@pytest.mark.asyncio
async def test_regenerate_token_missing_user_404():
    repo = FakeUserRepo(existing=set())
    with pytest.raises(UserNotFoundError):
        await _svc(repo).regenerate_token(3)


@pytest.mark.asyncio
async def test_regenerate_token_repo_returns_none_404():
    repo = FakeUserRepo(existing={3})  # exists but repo regen returns None
    with pytest.raises(UserNotFoundError):
        await _svc(repo).regenerate_token(3)


@pytest.mark.asyncio
async def test_regenerate_token_success():
    repo = FakeUserRepo(existing={3})
    repo.regen_results[3] = {"id": 3, "token": "or-new"}
    auth = FakeAuthService()
    out = await _svc(repo, auth_service=auth).regenerate_token(3)
    assert out == {"id": 3, "token": "or-new"}
    assert repo.regenerated == [3]
    assert auth.revoked_users == [3]


@pytest.mark.asyncio
async def test_regenerate_token_revokes_oidc_sessions():
    repo = FakeUserRepo(existing={3})
    repo.regen_results[3] = {"id": 3, "token": "or-new"}
    auth = FakeAuthService(repo.events)

    await _svc(repo, auth_service=auth).regenerate_token(3)

    assert auth.revoked_users == [3]
    assert repo.events == ["revoke", "regenerate"]


@pytest.mark.asyncio
async def test_regenerate_token_does_not_rotate_when_oidc_revocation_fails():
    repo = FakeUserRepo(existing={3})
    repo.regen_results[3] = {"id": 3, "token": "or-new"}
    auth = FakeAuthService(repo.events, fail_revoke=True)

    with pytest.raises(RuntimeError, match="revocation failed"):
        await _svc(repo, auth_service=auth).regenerate_token(3)

    assert repo.regenerated == []
    assert repo.events == ["revoke"]


@pytest.mark.asyncio
async def test_update_user_missing_404():
    repo = FakeUserRepo(existing=set())
    with pytest.raises(UserNotFoundError):
        await _svc(repo).update_user(2, UserUpdate(display_name="X"))


@pytest.mark.asyncio
async def test_update_user_returns_legacy_dict_shape():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="New", email="a@b.io", is_admin=True, file_quota=5, file_count=4)
    out = await _svc(repo).update_user(2, UserUpdate(display_name="New"))
    assert set(out) == {
        "id",
        "display_name",
        "external_user_id",
        "email",
        "is_admin",
        "created_at",
        "file_quota",
        "unfinished_jobs_limit",
        "file_count",
    }
    assert out["id"] == 2 and out["display_name"] == "New" and out["file_count"] == 4
    assert isinstance(out["created_at"], str)  # iso-formatted


@pytest.mark.asyncio
async def test_update_user_validates_email():
    repo = FakeUserRepo(existing={2})
    with pytest.raises(ValidationError):
        await _svc(repo).update_user(2, UserUpdate(email="bogus"))


@pytest.mark.asyncio
async def test_update_user_drops_mass_assignment_fields():
    """token / file_count / other non-profile columns must never reach the repo
    through the update payload (mass assignment)."""
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="X", is_admin=False, file_quota=5, file_count=4)
    # extra="ignore" drops unknown fields at parse; the service whitelist is the
    # second line of defence. Both are exercised here.
    body = UserUpdate.model_validate(
        {"display_name": "X", "is_admin": True, "token": "evil", "file_count": 999, "id": 7}
    )
    await _svc(repo).update_user(2, body)
    assert repo.updated, "repo.update_user was not called"
    _, fields = repo.updated[-1]
    assert "token" not in fields
    assert "file_count" not in fields
    assert "id" not in fields
    # whitelisted profile fields still pass through
    assert fields.get("display_name") == "X"
    assert fields.get("is_admin") is True


@pytest.mark.asyncio
async def test_update_user_revokes_oidc_sessions_when_admin_is_demoted():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="Admin", is_admin=True)
    auth = FakeAuthService(repo.events)

    out = await _svc(repo, auth_service=auth).update_user(2, UserUpdate(is_admin=False))

    assert out["is_admin"] is False
    assert auth.revoked_users == [2]
    assert repo.events == ["update", "revoke"]


@pytest.mark.asyncio
async def test_update_user_keeps_the_demotion_when_oidc_revocation_fails():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="Admin", is_admin=True)
    auth = FakeAuthService(repo.events, fail_revoke=True)

    with pytest.raises(RuntimeError, match="revocation failed"):
        await _svc(repo, auth_service=auth).update_user(2, UserUpdate(is_admin=False))

    assert repo._users[2].is_admin is False
    assert repo.events == ["update", "revoke"]


@pytest.mark.asyncio
async def test_update_user_keeps_oidc_sessions_when_the_update_is_rejected():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="Admin", is_admin=True)
    auth = FakeAuthService(repo.events)

    async def reject(user_id, **fields):
        raise ConflictError("Another user already has this email address.")

    repo.update_user = reject

    with pytest.raises(ConflictError):
        await _svc(repo, auth_service=auth).update_user(2, UserUpdate(is_admin=False, email="taken@example.org"))

    assert auth.revoked_users == []


@pytest.mark.asyncio
async def test_update_user_does_not_revoke_oidc_sessions_for_regular_profile_update():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="Admin", is_admin=True)
    auth = FakeAuthService()

    await _svc(repo, auth_service=auth).update_user(2, UserUpdate(display_name="Renamed"))

    assert auth.revoked_users == []


@pytest.mark.asyncio
@pytest.mark.parametrize("new_external_id", ["svc-renamed", ""])
@pytest.mark.parametrize(
    ("seed_user_ids", "message"),
    [
        pytest.param(frozenset({"svc-a"}), "change its external_user_id there", id="listed"),
        pytest.param(frozenset(), "removed from auth.seed_users", id="removed"),
    ],
)
async def test_update_user_refuses_external_id_change_on_a_managed_account(new_external_id, seed_user_ids, message):
    """auth.seed_users matches its rows on external_user_id: renaming or clearing
    it would orphan the row from its config entry (#1153)."""
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="svc", external_user_id="svc-a", managed_by_config=True)

    with pytest.raises(ConflictError, match=message):
        await _svc(repo, seed_user_ids=seed_user_ids).update_user(2, UserUpdate(external_user_id=new_external_id))

    assert repo.updated == []
    assert repo._users[2].external_user_id == "svc-a"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_admin", "seed_user_ids", "message"),
    [
        pytest.param(False, frozenset({"svc-a"}), "change its is_admin there", id="listed-demote"),
        pytest.param(True, frozenset(), "removed from auth.seed_users", id="removed-promote"),
    ],
)
async def test_update_user_refuses_admin_change_on_a_managed_account(is_admin, seed_user_ids, message):
    """Startup seeding sets the admin flag of a managed account on every boot
    (and drops it for a removed entry), so an API change would not last."""
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(
        id=2, display_name="svc", external_user_id="svc-a", is_admin=not is_admin, managed_by_config=True
    )
    auth = FakeAuthService()

    with pytest.raises(ConflictError, match=message):
        await _svc(repo, auth_service=auth, seed_user_ids=seed_user_ids).update_user(2, UserUpdate(is_admin=is_admin))

    assert repo.updated == []
    assert auth.revoked_users == []


@pytest.mark.asyncio
async def test_update_user_allows_restating_the_admin_flag_of_a_managed_account():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="svc", external_user_id="svc-a", is_admin=True, managed_by_config=True)

    out = await _svc(repo).update_user(2, UserUpdate(display_name="Renamed", is_admin=True))

    assert out["display_name"] == "Renamed"


@pytest.mark.asyncio
async def test_regenerate_token_refuses_a_removed_managed_account():
    """Its token is revoked again at every startup: a new one would not last."""
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="svc", external_user_id="svc-a", managed_by_config=True)
    repo.regen_results[2] = {"id": 2, "token": "or-new"}
    auth = FakeAuthService()

    with pytest.raises(ConflictError, match="removed from auth.seed_users"):
        await _svc(repo, auth_service=auth).regenerate_token(2)

    assert repo.regenerated == []
    assert auth.revoked_users == []


@pytest.mark.asyncio
async def test_regenerate_token_allows_a_listed_managed_account():
    """The way to cut a leaked token at once (user_auth.md)."""
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="svc", external_user_id="svc-a", managed_by_config=True)
    repo.regen_results[2] = {"id": 2, "token": "or-new"}

    out = await _svc(repo, seed_user_ids=frozenset({"svc-a"})).regenerate_token(2)

    assert out == {"id": 2, "token": "or-new"}
    assert repo.regenerated == [2]


@pytest.mark.asyncio
async def test_update_user_allows_other_fields_and_same_external_id_on_a_managed_account():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="svc", external_user_id="svc-a", managed_by_config=True)

    out = await _svc(repo).update_user(2, UserUpdate(display_name="Renamed", external_user_id="svc-a"))

    assert out["display_name"] == "Renamed"
    assert out["external_user_id"] == "svc-a"


@pytest.mark.asyncio
async def test_update_user_allows_external_id_change_on_an_unmanaged_account():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, display_name="u", external_user_id="old")

    out = await _svc(repo).update_user(2, UserUpdate(external_user_id="new"))

    assert out["external_user_id"] == "new"


# --------------------------------------------------------------------------- #
# get_current_user_info — quota-usage block (8F: moved out of the router)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_current_user_info_specific_quota_and_pending():
    job = FakeJobService(pending=3)
    svc = _svc(FakeUserRepo(), default_quota=10, job_service=job)

    out = await svc.get_current_user_info({"id": 7, "is_admin": False, "file_quota": 5, "file_count": 4})

    assert out["file_count"] == 4
    assert out["pending_files"] == 3
    assert out["total_files"] == 7
    assert out["file_quota"] == 5
    assert out["id"] == 7  # original fields preserved
    assert job.calls == [7]


@pytest.mark.asyncio
async def test_current_user_info_does_not_count_an_in_flight_upload_twice():
    """``users.file_count`` already holds the slots of uploads still indexing (#664)."""
    repo = FakeUserRepo()
    repo.indexed_files[7] = 4
    svc = _svc(repo, default_quota=10, job_service=FakeJobService(pending=3))

    out = await svc.get_current_user_info({"id": 7, "is_admin": False, "file_quota": 10, "file_count": 7})

    assert out["file_count"] == 4
    assert out["pending_files"] == 3
    assert out["total_files"] == 7
    assert repo.indexed_file_reads == [7]


@pytest.mark.asyncio
async def test_current_user_info_subtracts_held_slots_once_the_quota_is_lifted():
    """Slots reserved while capped stay held after the quota goes unlimited."""
    repo = FakeUserRepo()
    repo.indexed_files[7] = 3
    svc = _svc(repo, default_quota=-1, job_service=FakeJobService(pending=2))

    out = await svc.get_current_user_info({"id": 7, "is_admin": False, "file_quota": None, "file_count": 5})

    assert out["file_quota"] == -1
    assert out["file_count"] == 3
    assert out["total_files"] == 5
    assert repo.indexed_file_reads == [7]


@pytest.mark.asyncio
async def test_current_user_info_keeps_the_request_count_for_an_unknown_user():
    svc = _svc(FakeUserRepo(), default_quota=10, job_service=FakeJobService(pending=1))

    out = await svc.get_current_user_info({"id": 7, "is_admin": False, "file_quota": 10, "file_count": 5})

    assert out["file_count"] == 5
    assert out["total_files"] == 6


@pytest.mark.asyncio
async def test_current_user_info_admin_is_unlimited():
    svc = _svc(FakeUserRepo(), default_quota=10, job_service=FakeJobService(pending=1))
    out = await svc.get_current_user_info({"id": 1, "is_admin": True, "file_count": 2})
    assert out["file_quota"] == -1
    assert out["total_files"] == 3


@pytest.mark.asyncio
async def test_current_user_info_none_quota_falls_back_to_default():
    svc = _svc(FakeUserRepo(), default_quota=8, job_service=FakeJobService())
    out = await svc.get_current_user_info({"id": 2, "is_admin": False, "file_count": 0})
    assert out["file_quota"] == 8


@pytest.mark.asyncio
async def test_current_user_info_per_user_quota_overrides_negative_default():
    """Expose an explicit per-user quota even when the default is unlimited."""
    # Regression: an explicit per-user quota is surfaced even when the global
    # default is unlimited (-1). This previously returned -1 (unlimited),
    # silently ignoring the admin-set limit.
    svc = _svc(FakeUserRepo(), default_quota=-1, job_service=FakeJobService())
    out = await svc.get_current_user_info({"id": 2, "is_admin": False, "file_quota": 3, "file_count": 0})
    assert out["file_quota"] == 3


@pytest.mark.asyncio
async def test_current_user_info_negative_default_unlimited_without_override():
    """Keep the global unlimited default for users without an override."""
    # No per-user quota → inherits the unlimited global default.
    svc = _svc(FakeUserRepo(), default_quota=-1, job_service=FakeJobService())
    out = await svc.get_current_user_info({"id": 2, "is_admin": False, "file_count": 0})
    assert out["file_quota"] == -1


@pytest.mark.asyncio
async def test_admin_can_set_and_clear_queue_limit_without_changing_quota():
    repo = FakeUserRepo(existing={2})
    repo._users[2] = User(id=2, file_quota=9)
    service = _svc(repo)
    created = await service.create_user(UserCreate(display_name="Shared", unfinished_jobs_limit=-1))
    assert created["unfinished_jobs_limit"] == -1
    updated = await service.update_user(2, UserUpdate(unfinished_jobs_limit=7))
    assert updated["unfinished_jobs_limit"] == 7
    assert (await service.update_user(2, UserUpdate(display_name="New")))["unfinished_jobs_limit"] == 7
    cleared = await service.update_user(2, UserUpdate(unfinished_jobs_limit=None))
    assert cleared["unfinished_jobs_limit"] is None
    assert cleared["file_quota"] == 9


@pytest.mark.parametrize("model", [UserCreate, UserUpdate])
@pytest.mark.parametrize("value", [0, True, 2147483648])
def test_reject_invalid_queue_limit(model, value):
    with pytest.raises(ValueError, match="unfinished_jobs_limit"):
        model(unfinished_jobs_limit=value)
