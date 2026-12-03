"""Persist queue-owned external cleanup handoffs.

Revision ID: d9f1c27b5e44
Revises: d9f1c27b5e43
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d9f1c27b5e44"
down_revision: str | Sequence[str] | None = "d9f1c27b5e43"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_context().as_sql or not sa.inspect(op.get_bind()).has_table("queue_external_cleanups"):
        op.create_table(
            "queue_external_cleanups",
            sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column("kind", sa.Text(), nullable=False),
            sa.Column("dedupe_key", sa.Text(), nullable=False),
            sa.Column("job_id", sa.Text()),
            sa.Column("partition_name", sa.Text()),
            sa.Column("file_id", sa.Text()),
            sa.Column("attempt", sa.Integer()),
            sa.Column("collection_name", sa.Text()),
            sa.Column("target", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("lease_owner", sa.Text()),
            sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
            sa.Column(
                "created_at", sa.DateTime(timezone=True), server_default=sa.text("clock_timestamp()"), nullable=False
            ),
            sa.CheckConstraint(
                "kind IN ('uploaded_object', 'staged_vectors')",
                name="ck_queue_external_cleanups_kind",
            ),
            sa.CheckConstraint("jsonb_typeof(target) = 'object'", name="ck_queue_external_cleanups_target"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("dedupe_key", name="uq_queue_external_cleanups_dedupe_key"),
        )
    if op.get_context().as_sql or not _has_index("ix_queue_external_cleanups_claim"):
        op.create_index("ix_queue_external_cleanups_claim", "queue_external_cleanups", ["lease_expires_at", "id"])


def _has_index(name: str) -> bool:
    return any(index["name"] == name for index in sa.inspect(op.get_bind()).get_indexes("queue_external_cleanups"))


def downgrade() -> None:
    offline = op.get_context().as_sql
    if offline or sa.inspect(op.get_bind()).has_table("queue_external_cleanups"):
        if offline or _has_index("ix_queue_external_cleanups_claim"):
            op.drop_index("ix_queue_external_cleanups_claim", table_name="queue_external_cleanups")
        op.drop_table("queue_external_cleanups")
