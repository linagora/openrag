"""add retired_admin_tokens

The hash of each admin token a startup replaced with a new ``AUTH_TOKEN``. A
process that starts later with one of those values (an old pod during a rolling
update) no longer writes it back over the rotated token.

No data migration: the tokens replaced before this revision are not known, so a
process still holding one of them can put it back once more, as before.

Revision ID: 7a1c3e5b9d20
Revises: 335031c96fd2
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import table_exists

revision: str = "7a1c3e5b9d20"
down_revision: str | Sequence[str] | None = "335031c96fd2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "retired_admin_tokens"


def upgrade() -> None:
    # Guarded: ``metadata.create_all()`` runs at startup and may have created
    # the table before alembic reaches this revision.
    if not table_exists(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("token_hash", sa.String(64), primary_key=True),
            sa.Column("retired_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        )


def downgrade() -> None:
    if table_exists(_TABLE):
        op.drop_table(_TABLE)
