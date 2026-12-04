"""Track whether a committed queue catalog revision is visible in the vector store.

Revision ID: d9f1c27b5e45
Revises: d9f1c27b5e44
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d9f1c27b5e45"
down_revision: str | Sequence[str] | None = "d9f1c27b5e44"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    offline = op.get_context().as_sql
    if offline or not _has_column("indexed_published"):
        op.add_column(
            "files",
            sa.Column("indexed_published", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        )
    if offline or not _has_index("ix_files_queue_publication_pending"):
        op.create_index(
            "ix_files_queue_publication_pending",
            "files",
            ["indexed_by_job", "partition_name", "file_id"],
            postgresql_where=sa.text("indexed_by_job IS NOT NULL AND indexed_published = false"),
        )


def _has_column(name: str) -> bool:
    return any(column["name"] == name for column in sa.inspect(op.get_bind()).get_columns("files"))


def _has_index(name: str) -> bool:
    return any(index["name"] == name for index in sa.inspect(op.get_bind()).get_indexes("files"))


def downgrade() -> None:
    offline = op.get_context().as_sql
    if offline or _has_index("ix_files_queue_publication_pending"):
        op.drop_index("ix_files_queue_publication_pending", table_name="files")
    if offline or _has_column("indexed_published"):
        op.drop_column("files", "indexed_published")
