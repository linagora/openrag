"""Persist old vector revisions until queue replacement cleanup completes.

Revision ID: d9f1c27b5e43
Revises: d9f1c27b5e42
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d9f1c27b5e43"
down_revision: str | Sequence[str] | None = "d9f1c27b5e42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_context().as_sql or not sa.inspect(op.get_bind()).has_table("queue_vector_cleanups"):
        _create_cleanup_table()
    if op.get_context().as_sql or not _has_cleanup_index():
        op.create_index("ix_queue_vector_cleanups_file", "queue_vector_cleanups", ["partition_name", "file_id", "id"])


def _has_cleanup_index() -> bool:
    return any(
        index["name"] == "ix_queue_vector_cleanups_file"
        for index in sa.inspect(op.get_bind()).get_indexes("queue_vector_cleanups")
    )


def _create_cleanup_table() -> None:
    op.create_table(
        "queue_vector_cleanups",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("partition_name", sa.String(), nullable=False),
        sa.Column("file_id", sa.String(), nullable=False),
        sa.Column("collection_name", sa.String(), nullable=False),
        sa.Column("chunk_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("attempt > 0", name="ck_queue_vector_cleanups_attempt_positive"),
        sa.CheckConstraint(
            "jsonb_typeof(chunk_ids) = 'array' AND jsonb_array_length(chunk_ids) > 0",
            name="ck_queue_vector_cleanups_chunk_ids",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("job_id", "attempt", name="uq_queue_vector_cleanups_job_attempt"),
    )


def downgrade() -> None:
    offline = op.get_context().as_sql
    if offline or sa.inspect(op.get_bind()).has_table("queue_vector_cleanups"):
        if offline or _has_cleanup_index():
            op.drop_index("ix_queue_vector_cleanups_file", table_name="queue_vector_cleanups")
        op.drop_table("queue_vector_cleanups")
