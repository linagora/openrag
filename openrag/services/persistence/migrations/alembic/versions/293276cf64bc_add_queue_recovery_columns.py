"""Add the queue's recovery columns and the per-partition claim indexes (3b-2).

IDX_03B_SPEC section 10: ``failures`` (the runs charged to a job; poison is
``failures >= max_attempts``), ``first_failed_at`` (the start of a dependency
outage as the job saw it), ``run_alone`` (a solo run, P3/P6), ``error_code``
(the public failure code, P4), ``claimed_at`` (a partition's turn, P5/P7) and
``vector_removal_pending`` (a job that ended with no later run still has chunks
to remove, section 4). Every default is a constant or null, so no ``ADD COLUMN`` rewrites the table.

The claim orders partitions, not users (P7): the per-user claim index is
replaced by a per-partition one, and two more indexes give a partition's turn
and its running count in one probe each. The token index lets the sweeper find
the callback tokens a dead sender left without scanning settled history, and
another the jobs whose chunks are still to remove. The per-partition count of
unfinished jobs gets its index here too (P7's limit).

Revision ID: 293276cf64bc
Revises: 591ae1b145c9
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from services.persistence.migrations.alembic.schema_helpers import column_exists, index_exists

revision: str = "293276cf64bc"
down_revision: str | Sequence[str] | None = "591ae1b145c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "jobs"


def _columns() -> tuple[sa.Column, ...]:
    return (
        sa.Column("failures", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("first_failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("run_alone", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("vector_removal_pending", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


# name, columns, partial predicate
_INDEXES: tuple[tuple[str, list, str], ...] = (
    (
        "ix_jobs_queue_partition_claim",
        ["lane", "partition", sa.text("priority DESC"), "created_at", "id"],
        "status = 'QUEUED'",
    ),
    (
        "ix_jobs_queue_partition_turn",
        ["lane", "partition", sa.text("claimed_at DESC")],
        "claimed_at IS NOT NULL",
    ),
    (
        "ix_jobs_queue_running_partition",
        ["lane", "partition"],
        "status = 'SERIALIZING' AND lane IS NOT NULL",
    ),
    (
        "ix_jobs_queue_callback_token",
        ["completed_at"],
        "lane IS NOT NULL AND payload ? 'callback_token_encrypted'",
    ),
    (
        "ix_jobs_queue_vector_removal",
        ["id"],
        "vector_removal_pending",
    ),
    (
        "ix_jobs_queue_unfinished_partition",
        ["partition"],
        "lane IS NOT NULL AND status IN ('QUEUED', 'SERIALIZING')",
    ),
)

_USER_CLAIM_INDEX = "ix_jobs_queue_user_claim"


def _index_validity(index: str) -> bool | None:
    return (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT i.indisvalid
                  FROM pg_catalog.pg_index i
                  JOIN pg_catalog.pg_class idx ON idx.oid = i.indexrelid
                 WHERE i.indrelid = to_regclass(:table_name) AND idx.relname = :index_name
                """
            ),
            {"table_name": _TABLE, "index_name": index},
        )
        .scalar_one_or_none()
    )


def upgrade() -> None:
    for column in _columns():
        if not column_exists(_TABLE, column.name):
            op.add_column(_TABLE, column)

    validity = {name: _index_validity(name) for name, _, _ in _INDEXES}
    drop_user_claim = index_exists(_TABLE, _USER_CLAIM_INDEX)
    if all(valid is True for valid in validity.values()) and not drop_user_claim:
        return
    # Build without holding up writes, and recover from a cancelled concurrent
    # build (an invalid index), as the claim index of 3b-1 does.
    with op.get_context().autocommit_block():
        for name, columns, where in _INDEXES:
            if validity[name] is True:
                continue
            if validity[name] is False:
                op.drop_index(name, table_name=_TABLE, postgresql_concurrently=True)
            op.create_index(
                name,
                _TABLE,
                columns,
                postgresql_where=sa.text(where),
                postgresql_concurrently=True,
            )
        if drop_user_claim:
            op.drop_index(_USER_CLAIM_INDEX, table_name=_TABLE, postgresql_concurrently=True)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        if not index_exists(_TABLE, _USER_CLAIM_INDEX):
            op.create_index(
                _USER_CLAIM_INDEX,
                _TABLE,
                ["lane", "user_id", sa.text("priority DESC"), "created_at", "id"],
                postgresql_where=sa.text("status = 'QUEUED'"),
                postgresql_concurrently=True,
            )
        for name, _, _ in reversed(_INDEXES):
            if index_exists(_TABLE, name):
                op.drop_index(name, table_name=_TABLE, postgresql_concurrently=True)
    for column in reversed(_columns()):
        if column_exists(_TABLE, column.name):
            op.drop_column(_TABLE, column.name)
