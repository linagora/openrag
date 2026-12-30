"""Record a queue job's workspace attachment, so a recovering attempt finishes it rather than replays it.

The commit records each requested workspace id with the workspace row it
names then, and the attachment marks each one done as it inserts. A later
attempt of the job attaches only what isn't done, to the same rows: a link
removed since, or a workspace recreated with the same id, is left alone.

Revision ID: 335031c96fd2
Revises: b86d90f731ac
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from schema_helpers import column_exists
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "335031c96fd2"
down_revision: str | Sequence[str] | None = "b86d90f731ac"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if not column_exists("jobs", "workspace_attachment"):
        op.add_column("jobs", sa.Column("workspace_attachment", JSONB(), nullable=True))


def downgrade() -> None:
    if column_exists("jobs", "workspace_attachment"):
        op.drop_column("jobs", "workspace_attachment")
