"""add retired_admin_tokens and last_auth_token

``retired_admin_tokens``: the hash of each admin token a startup replaced with a
new ``AUTH_TOKEN``. ``last_auth_token``: the hash of the last ``AUTH_TOKEN``
written, retired too when a regenerated token had taken its place. A process that starts later with one of those values (an old pod during a rolling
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

_RETIRED = "retired_admin_tokens"
_LAST = "last_auth_token"


def upgrade() -> None:
    # Guarded: ``metadata.create_all()`` runs at startup and may have created
    # the tables before alembic reaches this revision.
    if not table_exists(_RETIRED):
        op.create_table(
            _RETIRED,
            sa.Column("token_hash", sa.String(64), primary_key=True),
            sa.Column("retired_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        )
    if not table_exists(_LAST):
        op.create_table(
            _LAST,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("token_hash", sa.String(64), nullable=False),
            sa.CheckConstraint("id = 1", name="ck_last_auth_token_one_row"),
        )


def downgrade() -> None:
    for table in (_LAST, _RETIRED):
        if table_exists(table):
            op.drop_table(table)
