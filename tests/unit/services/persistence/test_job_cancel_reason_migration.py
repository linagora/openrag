"""The job cancel-reason migration is additive and safe to re-run."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest


@pytest.fixture
def migration(monkeypatch):
    alembic_dir = (
        Path(__file__).resolve().parents[4] / "openrag" / "services" / "persistence" / "migrations" / "alembic"
    )
    monkeypatch.syspath_prepend(str(alembic_dir))
    return importlib.import_module(
        "services.persistence.migrations.alembic.versions.0de6450b70b9_add_jobs_cancel_reason"
    )


class _FakeOp:
    def __init__(self) -> None:
        self.added: list[tuple[str, object]] = []
        self.dropped: list[tuple[str, str]] = []

    def add_column(self, table: str, column: object) -> None:
        self.added.append((table, column))

    def drop_column(self, table: str, column: str) -> None:
        self.dropped.append((table, column))


def test_upgrade_adds_a_nullable_column(monkeypatch, migration) -> None:
    op = _FakeOp()
    monkeypatch.setattr(migration, "op", op)
    monkeypatch.setattr(migration, "column_exists", lambda _table, _column: False)

    migration.upgrade()

    [(table, column)] = op.added
    assert (table, column.name, column.nullable) == ("jobs", "cancel_reason", True)


@pytest.mark.parametrize("step", ["upgrade", "downgrade"])
def test_each_step_is_a_no_op_when_already_applied(monkeypatch, migration, step) -> None:
    op = _FakeOp()
    monkeypatch.setattr(migration, "op", op)
    # create_all at startup already made the column; a downgrade already dropped it.
    monkeypatch.setattr(migration, "column_exists", lambda _table, _column: step == "upgrade")

    getattr(migration, step)()

    assert (op.added, op.dropped) == ([], [])


def test_downgrade_drops_the_column(monkeypatch, migration) -> None:
    op = _FakeOp()
    monkeypatch.setattr(migration, "op", op)
    monkeypatch.setattr(migration, "column_exists", lambda _table, _column: True)

    migration.downgrade()

    assert op.dropped == [("jobs", "cancel_reason")]
