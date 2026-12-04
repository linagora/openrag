"""Record queue identity on the catalog revision committed by a job.

Revision ID: d9f1c27b5e42
Revises: d9f1c27b5e41
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import check_constraint_exists, column_exists
from sqlalchemy.dialects import postgresql

revision: str = "d9f1c27b5e42"
down_revision: str | Sequence[str] | None = "d9f1c27b5e41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if not column_exists("files", "indexed_by_attempt"):
        op.add_column("files", sa.Column("indexed_by_attempt", sa.Integer(), nullable=True))
    if not column_exists("files", "indexed_topic_tags"):
        op.add_column("files", sa.Column("indexed_topic_tags", postgresql.JSONB(), nullable=True))
    if not check_constraint_exists("files", "ck_files_queue_commit_marker_pair"):
        op.create_check_constraint(
            "ck_files_queue_commit_marker_pair",
            "files",
            "(indexed_by_job IS NULL) = (indexed_by_attempt IS NULL) AND "
            "(indexed_by_attempt IS NULL OR indexed_by_attempt > 0)",
        )


def downgrade() -> None:
    if check_constraint_exists("files", "ck_files_queue_commit_marker_pair"):
        op.drop_constraint("ck_files_queue_commit_marker_pair", "files", type_="check")
    if column_exists("files", "indexed_by_attempt"):
        op.drop_column("files", "indexed_by_attempt")
    if column_exists("files", "indexed_topic_tags"):
        op.drop_column("files", "indexed_topic_tags")
