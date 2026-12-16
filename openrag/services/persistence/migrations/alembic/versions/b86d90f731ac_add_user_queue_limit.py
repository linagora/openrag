"""Allow admins to override the queue limit for a shared account.

Revision ID: b86d90f731ac
Revises: a48c6a902df3
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import column_exists

revision: str = "b86d90f731ac"
down_revision: str | Sequence[str] | None = "a48c6a902df3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if not column_exists("users", "unfinished_jobs_limit"):
        op.add_column("users", sa.Column("unfinished_jobs_limit", sa.Integer(), nullable=True))


def downgrade() -> None:
    if column_exists("users", "unfinished_jobs_limit"):
        op.drop_column("users", "unfinished_jobs_limit")
