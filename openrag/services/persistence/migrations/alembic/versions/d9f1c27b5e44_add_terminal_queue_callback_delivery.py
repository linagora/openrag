"""Persist callback delivery state for recovered queue failures.

Revision ID: d9f1c27b5e44
Revises: d9f1c27b5e43
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d9f1c27b5e44"
down_revision: str | Sequence[str] | None = "d9f1c27b5e43"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_context().as_sql or not _has_column("queue_callback_state"):
        op.add_column("jobs", sa.Column("queue_callback_state", sa.Text(), nullable=True))
    if op.get_context().as_sql or not _has_column("queue_callback_attempts"):
        op.add_column(
            "jobs",
            sa.Column("queue_callback_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        )
    if op.get_context().as_sql or not _has_column("queue_callback_available_at"):
        op.add_column(
            "jobs",
            sa.Column(
                "queue_callback_available_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
        )
    if op.get_context().as_sql or not _has_column("queue_callback_lease_owner"):
        op.add_column("jobs", sa.Column("queue_callback_lease_owner", sa.Text(), nullable=True))
    if op.get_context().as_sql or not _has_column("queue_callback_lease_expires_at"):
        op.add_column("jobs", sa.Column("queue_callback_lease_expires_at", sa.DateTime(timezone=True), nullable=True))
    if op.get_context().as_sql or not _has_constraint("ck_jobs_queue_callback_state"):
        op.create_check_constraint(
            "ck_jobs_queue_callback_state",
            "jobs",
            "queue_callback_state IS NULL OR queue_callback_state IN ('PENDING', 'DELIVERED', 'ABANDONED')",
        )
    if op.get_context().as_sql or not _has_index("ix_jobs_queue_callback_due"):
        op.create_index(
            "ix_jobs_queue_callback_due",
            "jobs",
            ["queue_callback_available_at", "id"],
            postgresql_where=sa.text("queue_callback_state = 'PENDING'"),
        )


def _has_column(name: str) -> bool:
    return any(column["name"] == name for column in sa.inspect(op.get_bind()).get_columns("jobs"))


def _has_constraint(name: str) -> bool:
    return any(constraint["name"] == name for constraint in sa.inspect(op.get_bind()).get_check_constraints("jobs"))


def _has_index(name: str) -> bool:
    return any(index["name"] == name for index in sa.inspect(op.get_bind()).get_indexes("jobs"))


def downgrade() -> None:
    offline = op.get_context().as_sql
    if offline or _has_index("ix_jobs_queue_callback_due"):
        op.drop_index("ix_jobs_queue_callback_due", table_name="jobs")
    if offline or _has_constraint("ck_jobs_queue_callback_state"):
        op.drop_constraint("ck_jobs_queue_callback_state", "jobs", type_="check")
    for column in (
        "queue_callback_lease_expires_at",
        "queue_callback_lease_owner",
        "queue_callback_available_at",
        "queue_callback_attempts",
        "queue_callback_state",
    ):
        if offline or _has_column(column):
            op.drop_column("jobs", column)
