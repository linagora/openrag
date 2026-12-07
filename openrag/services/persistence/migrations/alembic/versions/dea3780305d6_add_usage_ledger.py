"""Add the usage ledger.

What each OpenRAG user's calls consumed, one row per minute, end user,
partition, operation, model and kind of quantity (tokens, pages or seconds).
``GET /usage/records`` serves the rows whose minute is closed.

Revision ID: dea3780305d6
Revises: d9f1c27b5e40
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import table_exists

revision: str = "dea3780305d6"
down_revision: str | Sequence[str] | None = "d9f1c27b5e40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "usage_ledger"
_INDEXES = {
    "ix_usage_ledger_user_bucket_row": ["user_id", "bucket_start", "row_id"],
    "ix_usage_ledger_bucket_start": ["bucket_start"],
}


def upgrade() -> None:
    # create_all() runs at startup before alembic, so a fresh database already
    # has the table and its indexes: create them together or not at all.
    if table_exists(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("user_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("bucket_start", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("operation", sa.String(), primary_key=True),
        sa.Column("end_user", sa.String(), primary_key=True, server_default=""),
        sa.Column("partition", sa.String(), primary_key=True, server_default=""),
        sa.Column("model", sa.String(), primary_key=True),
        sa.Column("unit", sa.String(), primary_key=True, server_default=""),
        sa.Column("row_id", sa.String(), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("cached_input_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("reasoning_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("units", sa.Float(), server_default="0", nullable=False),
        sa.CheckConstraint("operation IN ('question','indexing')", name="ck_usage_ledger_operation"),
        sa.CheckConstraint("unit IN ('','page','second')", name="ck_usage_ledger_unit"),
    )
    for name, columns in _INDEXES.items():
        op.create_index(name, _TABLE, columns)


def downgrade() -> None:
    # Dropping the table drops its indexes.
    if table_exists(_TABLE):
        op.drop_table(_TABLE)
