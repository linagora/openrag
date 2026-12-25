"""UserService — user CRUD orchestration (Phase 8A.2).

Business logic extracted from ``routers/users.py``. The legacy router was
already mostly delegation (each endpoint issued one Ray ``vectordb``
user call); this service owns the parts that were *not* pure
delegation: input validation, the default-quota rule, and the
existence / not-found semantics. It talks to the Phase 7
:class:`UserRepository` directly instead of the Ray ``vectordb`` actor.

Response shape is kept identical to the legacy endpoints — the repo's
``*_dict`` helpers reproduce the exact ``PartitionFileManager`` dict
contract the Ray actor used to expose, so existing clients are
unaffected.

Owner-partition cascade (restored in Phase 8B): the legacy Ray
``delete_user`` deleted every partition the user owned (Milvus +
Postgres) before removing the row. That cross-cutting delete is owned by
PartitionService; :meth:`delete_user` composes it so the behaviour
matches the legacy endpoint again.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, NoReturn

from core.models.user import PartitionRole, User, UserPartition
from core.utils.consts import DEFAULT_ADMIN_USER_ID, DEFAULT_PARTITION_NAME
from core.utils.exceptions import ConflictError, UserNotFoundError, ValidationError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.models.user import UserCreate, UserUpdate
    from core.ports.partition_membership_repo import PartitionMembershipRepository
    from core.ports.user_repo import UserRepository
    from services.orchestrators.auth_service import AuthService
    from services.orchestrators.job_service import JobService
    from services.orchestrators.partition_service import PartitionService

logger = get_logger()

# Pragmatic, permissive address shape — the IdP / caller is the real
# source of truth; this only rejects obviously malformed input.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MAX_DISPLAY_NAME = 255

# Fields a caller may set via update_user. The repository accepts additional
# fields for internal flows, so this service-level whitelist keeps token,
# file_count, id, and created_at out of user-update payloads.
_UPDATABLE_USER_FIELDS = frozenset(
    {"display_name", "external_user_id", "email", "is_admin", "file_quota", "unfinished_jobs_limit"}
)


class UserService:
    """User account CRUD — validation + repo delegation."""

    def __init__(
        self,
        *,
        user_repo: UserRepository,
        auth_service: AuthService,
        default_file_quota: int,
        partition_service: PartitionService,
        membership_repo: PartitionMembershipRepository,
        job_service: JobService,
        seed_user_ids: frozenset[str] = frozenset(),
    ) -> None:
        self._user_repo = user_repo
        # Injected so future phases can consolidate authz decisions
        # (e.g. require_admin) on the service rather than the HTTP layer.
        self._auth_service = auth_service
        # Legacy ``file_quota_per_user`` (config.rdb.default_file_quota).
        # Only applied as a creation default when > 0, matching the old
        # ``vectordb.create_user`` behaviour.
        self._default_file_quota = default_file_quota
        # 8B: reinstating the owner-partition cascade dropped in 8A.2.
        # delete_user must also delete every partition the user owns
        # (Milvus + Postgres) — that cross-cutting delete is owned by
        # PartitionService, so UserService composes it.
        self._partition_service = partition_service
        self._membership_repo = membership_repo
        # /users/info reports quota usage = indexed files + pending
        # indexing tasks. The pending count comes from the TaskStateManager
        # actor, which JobService wraps (8H excepts JobService, not
        # UserService) — so UserService composes JobService rather than
        # holding a Ray handle itself.
        self._job_service = job_service
        # external_user_id of every auth.seed_users entry this process booted
        # with: a managed account still listed there cannot be deleted.
        self._seed_user_ids = seed_user_ids

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_profile(display_name: Any, email: Any) -> None:
        if isinstance(display_name, str) and len(display_name) > _MAX_DISPLAY_NAME:
            raise ValidationError(
                f"display_name exceeds {_MAX_DISPLAY_NAME} characters.",
                status_code=400,
            )
        if isinstance(email, str) and email.strip() and not _EMAIL_RE.match(email.strip()):
            raise ValidationError("Invalid email address.", status_code=400)

    async def _ensure_exists(self, user_id: int) -> None:
        if not await self._user_repo.user_exists(user_id):
            logger.warning(f"User with ID {user_id} does not exist.")
            raise UserNotFoundError(f"User with ID {user_id} does not exist.")

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    async def create_user(self, body: UserCreate) -> dict:
        """Create a user, returning the legacy dict (token shown once)."""
        fields = body.model_dump()
        self._validate_profile(fields.get("display_name"), fields.get("email"))

        file_quota = fields.get("file_quota")
        if self._default_file_quota > 0 and file_quota is None:
            file_quota = self._default_file_quota

        user = await self._user_repo.create_legacy_user(
            display_name=fields.get("display_name"),
            external_user_id=fields.get("external_user_id"),
            email=fields.get("email"),
            is_admin=fields.get("is_admin", False),
            file_quota=file_quota,
            unfinished_jobs_limit=body.unfinished_jobs_limit,
        )
        logger.info("Created new user", user_id=user["id"])
        return user

    async def get_current_user_info(self, user: dict) -> dict:
        """Augment the authenticated user with the quota-usage block.

        ``user`` is the request-state dict the auth middleware set (no DB
        fetch — identical to the legacy ``/users/info`` handler). Quota
        rule: admins are unlimited; a per-user quota of ``None`` falls back
        to the global default; a resolved quota ``< 0`` means unlimited (so
        a negative *global default* only makes users unlimited when they
        have no per-user override). ``file_quota`` is surfaced as ``-1``
        when unlimited.
        """
        is_admin = user.get("is_admin", False)
        if is_admin:
            user_quota: float | int = float("inf")
        else:
            user_quota = user.get("file_quota", None)
            if user_quota is None:
                user_quota = self._default_file_quota
            if user_quota < 0:
                user_quota = float("inf")

        # ``users.file_count`` also holds the slots of uploads still in flight
        # (#664), which ``pending_files`` already reports. Take them out so
        # ``file_count`` stays the indexed files. Whatever the quota now: a
        # user can still hold slots reserved before it was lifted. Both come
        # from one read, so a slot consumed in between is never counted twice.
        file_count = user.get("file_count", 0) or 0
        user_id = user.get("id")
        if user_id is not None:
            indexed = await self._user_repo.count_indexed_files(user_id)
            if indexed is not None:
                file_count = max(indexed, 0)
        pending_count = await self._job_service.get_user_pending_task_count(user_id)
        total = file_count + pending_count

        return {
            **user,
            "file_count": file_count,
            "pending_files": pending_count,
            "total_files": total,
            "file_quota": -1 if user_quota == float("inf") else user_quota,
        }

    async def list_users(self) -> list[dict]:
        users = await self._user_repo.list_users_dict()
        logger.debug("Returned list of users.", user_count=len(users))
        return users

    async def get_user(self, user_id: int) -> dict:
        await self._ensure_exists(user_id)
        user = await self._user_repo.get_user_dict_by_id(user_id)
        if user is None:
            raise UserNotFoundError(f"User '{user_id}' not found")
        return user

    async def delete_user(self, user_id: int) -> None:
        """Delete a user, cascading partitions the user owns first.

        Mirrors the legacy Ray ``delete_user``: every partition where the
        user holds the ``owner`` role is deleted (vectors + relational
        rows, via PartitionService) before the user row is removed. The
        ``default`` partition is kept, since it cannot be deleted; only the
        user's membership in it goes, with the user row. If the user owned
        it, the seeded admin is made its owner so it never ends up without
        anyone allowed to manage its members.
        """
        await self._ensure_exists(user_id)
        existing_user = await self._user_repo.get_user(user_id)
        if existing_user is None:
            raise UserNotFoundError(f"User '{user_id}' not found")
        if existing_user.managed_by_config and existing_user.external_user_id in self._seed_user_ids:
            # The next startup would recreate the entry under a new id with
            # only its listed memberships, after its partitions were deleted.
            # Once the entry is removed (and the token revoked at startup) the
            # row is no longer listed and can be deleted.
            raise ConflictError(
                f"User '{user_id}' is managed by configuration (auth.seed_users): "
                "remove its entry there and restart the API before deleting it"
            )
        owned_all = [
            p["partition"]
            for p in await self._membership_repo.list_user_partitions_dict(user_id)
            if p.get("role") == "owner"
        ]
        owned = [p for p in owned_all if p != DEFAULT_PARTITION_NAME]
        for partition in owned:
            await self._partition_service.delete_partition(partition)
        if DEFAULT_PARTITION_NAME in owned_all and user_id != DEFAULT_ADMIN_USER_ID:
            await self._membership_repo.assign_partition(
                UserPartition(
                    user_id=DEFAULT_ADMIN_USER_ID,
                    partition=DEFAULT_PARTITION_NAME,
                    role=PartitionRole.OWNER,
                )
            )
        await self._user_repo.delete_user(user_id)
        logger.info("Deleted user", user_id=user_id, cascaded_partitions=len(owned))

    def _refuse_managed_change(self, user: User, setting: str) -> NoReturn:
        """Raise a 409: ``setting`` of a managed account is decided by auth.seed_users.

        Startup seeding rewrites it on every boot, so an API change would only
        last until the next restart. A listed account is changed in its entry.
        A removed one keeps ``managed_by_config`` and is revoked at every
        startup: listing it again restores it, deleting it ends it.
        """
        if user.external_user_id in self._seed_user_ids:
            raise ConflictError(
                f"User '{user.id}' is managed by configuration (auth.seed_users): "
                f"change its {setting} there, not through the API"
            )
        raise ConflictError(
            f"User '{user.id}' was removed from auth.seed_users and is revoked at every API startup: "
            "list it there again, or delete the account"
        )

    async def regenerate_token(self, user_id: int) -> dict:
        await self._ensure_exists(user_id)
        existing_user = await self._user_repo.get_user(user_id)
        if (
            existing_user is not None
            and existing_user.managed_by_config
            and existing_user.external_user_id not in self._seed_user_ids
        ):
            # A listed account may still be regenerated: it cuts a leaked token
            # at once, until the next startup writes its secret again.
            self._refuse_managed_change(existing_user, "token")
        revoked = await self._auth_service.revoke_oidc_sessions_by_user(user_id)
        user = await self._user_repo.regenerate_user_token(user_id)
        if user is None:
            raise UserNotFoundError(f"User '{user_id}' not found")
        logger.info("Regenerated user token", user_id=user_id, revoked_oidc_sessions=revoked)
        return user

    async def update_user(self, user_id: int, body: UserUpdate) -> dict:
        await self._ensure_exists(user_id)
        updates = body.model_dump(exclude_unset=True)
        updates = {k: v for k, v in updates.items() if k in _UPDATABLE_USER_FIELDS}
        self._validate_profile(updates.get("display_name"), updates.get("email"))

        existing_user = await self._user_repo.get_user(user_id)
        if existing_user is None:
            raise UserNotFoundError(f"User '{user_id}' not found")
        if existing_user.managed_by_config:
            # auth.seed_users matches its rows on external_user_id, and startup
            # seeding sets the admin flag (or drops it, for a removed entry).
            for setting in ("external_user_id", "is_admin"):
                if setting in updates and updates[setting] != getattr(existing_user, setting):
                    self._refuse_managed_change(existing_user, setting)
        demotes_admin = existing_user.is_admin and updates.get("is_admin") is False

        user = await self._user_repo.update_user(user_id, **updates)
        if user is None:
            raise UserNotFoundError(f"User '{user_id}' not found")
        # Revoke only once the write has succeeded: a rejected update must not
        # sign the user out.
        revoked = 0
        if demotes_admin:
            revoked = await self._auth_service.revoke_oidc_sessions_by_user(user_id)
        logger.info("Updated user info", user_id=user_id, revoked_oidc_sessions=revoked)
        return {
            "id": user.id,
            "display_name": user.display_name,
            "external_user_id": user.external_user_id,
            "email": user.email,
            "is_admin": user.is_admin,
            "created_at": user.created_at.isoformat() if user.created_at else None,
            "file_quota": user.file_quota,
            "unfinished_jobs_limit": user.unfinished_jobs_limit,
            "file_count": user.file_count,
        }


__all__ = ["UserService"]
