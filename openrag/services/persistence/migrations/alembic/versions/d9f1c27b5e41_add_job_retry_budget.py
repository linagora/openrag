"""Track retry budget separately from monotonic claim attempts.

Revision ID: d9f1c27b5e41
Revises: a9e3b2c4d5f6
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import column_exists

revision: str = "d9f1c27b5e41"
down_revision: str | Sequence[str] | None = "a9e3b2c4d5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if not column_exists("jobs", "retries_used"):
        op.add_column("jobs", sa.Column("retries_used", sa.Integer(), server_default=sa.text("0"), nullable=False))


def downgrade() -> None:
    if column_exists("jobs", "retries_used"):
        op.drop_column("jobs", "retries_used")
