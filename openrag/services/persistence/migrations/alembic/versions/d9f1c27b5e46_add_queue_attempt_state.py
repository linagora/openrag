"""Add durable 3b-2 attempt and retry state.

Revision ID: d9f1c27b5e46
Revises: d9f1c27b5e45
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import column_exists, index_exists

revision: str = "d9f1c27b5e46"
down_revision: str | Sequence[str] | None = "d9f1c27b5e45"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    sa.Column("failures", sa.Integer(), server_default=sa.text("0"), nullable=False),
    sa.Column("first_failed_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("run_alone", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    sa.Column("error_code", sa.Text(), nullable=True),
    sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
)


def upgrade() -> None:
    for column in _COLUMNS:
        if not column_exists("jobs", column.name):
            op.add_column("jobs", column)
    if index_exists("jobs", "ix_jobs_queue_user_claim"):
        op.drop_index("ix_jobs_queue_user_claim", table_name="jobs")
    if not index_exists("jobs", "ix_jobs_queue_running_partition"):
        op.create_index(
            "ix_jobs_queue_running_partition",
            "jobs",
            ["lane", "partition"],
            postgresql_where=sa.text("status = 'SERIALIZING' AND lane IS NOT NULL"),
        )
    if not index_exists("jobs", "ix_jobs_queue_partition_turn"):
        op.create_index("ix_jobs_queue_partition_turn", "jobs", ["lane", "partition", sa.text("claimed_at DESC")])


def downgrade() -> None:
    if not index_exists("jobs", "ix_jobs_queue_user_claim"):
        op.create_index(
            "ix_jobs_queue_user_claim",
            "jobs",
            ["lane", "user_id", sa.text("priority DESC"), "created_at", "id"],
            postgresql_where=sa.text("status = 'QUEUED'"),
        )
    if index_exists("jobs", "ix_jobs_queue_partition_turn"):
        op.drop_index("ix_jobs_queue_partition_turn", table_name="jobs")
    if index_exists("jobs", "ix_jobs_queue_running_partition"):
        op.drop_index("ix_jobs_queue_running_partition", table_name="jobs")
    for column in reversed(_COLUMNS):
        if column_exists("jobs", column.name):
            op.drop_column("jobs", column.name)
