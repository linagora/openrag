from __future__ import annotations

import importlib.util
import io
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from core.models.chunk import Chunk, chunk_generation
from services.storage.catalog_searcher import CatalogSearcher
from sqlalchemy.dialects import postgresql

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"

INDEXED = datetime(2025, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
RESTORED = datetime(2025, 6, 1, tzinfo=UTC)
MARKER = "_openrag_indexing_task_id"


def _load(monkeypatch, name):
    monkeypatch.syspath_prepend(str(_SCRIPTS))
    spec = importlib.util.spec_from_file_location(f"{name}_script", _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def backup(monkeypatch):
    return _load(monkeypatch, "backup")


@pytest.fixture
def restore(monkeypatch):
    return _load(monkeypatch, "restore")


class FakeCatalog:
    def __init__(self):
        self.files = {}

    def execute(self, statement):
        compiled = statement.compile(dialect=postgresql.dialect())
        sql, params = str(compiled), compiled.params
        if sql.startswith("INSERT INTO files"):
            row = {"indexed_at": RESTORED, **params}
            self.files[row["partition_name"], row["file_id"]] = row
        elif sql.startswith("UPDATE files"):
            row = self.files[params["partition_name_1"], params["file_id_1"]]
            if row["indexed_at"] == params["indexed_at_1"]:
                row["indexed_at"] = params["indexed_at"]
        result = MagicMock()
        result.first.return_value = None
        return result

    def commit(self):
        pass


def _chunk(stamp, file_id="report", marked=True):
    chunk = {"_id": 1, "partition": "docs", "file_id": file_id, "text": "t", "indexed_at": stamp.isoformat()}
    if marked:
        chunk[MARKER] = "task"
    return chunk


def _restore(restore, documents, chunks, batch_size=2, dry_run=False, logger=None, on_insert=None):
    catalog, client, added, undated = FakeCatalog(), MagicMock(), {}, {}

    def insert(collection_name, data):
        if on_insert:
            on_insert(catalog)
        return {"insert_count": len(data)}

    client.insert.side_effect = insert
    rdb = [{"name": "docs"}, *documents]
    restore.read_rdb_section(
        io.StringIO("".join(json.dumps(line) + "\n" for line in rdb) + "\n"),
        catalog,
        None,
        added,
        {},
        MagicMock(),
        1,
        dry_run=dry_run,
        undated=undated,
    )
    restore.read_vdb_section(
        io.StringIO("".join(json.dumps(chunk) + "\n" for chunk in chunks)),
        "collection",
        added,
        client,
        batch_size,
        logger or MagicMock(),
        dry_run=dry_run,
        conn=catalog,
        undated=undated,
    )
    inserted = [chunk for call in client.insert.call_args_list for chunk in call.kwargs["data"]]
    return catalog, inserted


async def _search(catalog, chunks):
    found = []
    for position, row in enumerate(chunks):
        chunk = Chunk(id=str(position), partition=row["partition"], document_id=row["file_id"], text=row["text"])
        chunk._generation = chunk_generation(row)
        found.append(chunk)

    async def search(**kwargs):
        return found

    async def get_indexed_documents(keys):
        return {key: catalog.files[key]["indexed_at"] for key in keys}

    searcher = CatalogSearcher(
        SimpleNamespace(search=search), SimpleNamespace(get_indexed_documents=get_indexed_documents)
    )
    return [chunk.id for chunk in await searcher.search(query="q", partition=["docs"], top_k=10)]


async def test_a_restored_file_keeps_its_indexing_time_and_is_searchable(backup, restore, monkeypatch):
    row = SimpleNamespace(
        file_id="report",
        partition_name="docs",
        relationship_id=None,
        parent_id=None,
        file_metadata={"filename": "report.txt", "indexed_at": "2020-01-01T00:00:00+00:00"},
        indexed_at=INDEXED.astimezone(timezone(timedelta(hours=2))),
    )
    conn = MagicMock()
    conn.execute.return_value.all.return_value = [row]
    out = io.StringIO()
    backup.dump_rdb_part(out, conn, {"docs": {"created_at": INDEXED.isoformat()}}, MagicMock())
    document = json.loads(out.getvalue().splitlines()[2])
    assert datetime.fromisoformat(document["_openrag_indexed_at"]) == INDEXED

    catalog, chunks = _restore(restore, [document], [_chunk(INDEXED)])

    restored = catalog.files["docs", "report"]
    assert restored["indexed_at"] == INDEXED
    assert restored["file_metadata"] == {"file_id": "report", **row.file_metadata}
    assert await _search(catalog, chunks) == ["0"]


@pytest.mark.parametrize("batch_size", [1, 10])
async def test_an_older_backup_takes_the_time_of_the_newest_marked_chunk(restore, batch_size):
    older, newer = INDEXED - timedelta(days=1), INDEXED + timedelta(days=1)

    catalog, chunks = _restore(
        restore,
        [{"file_id": "report"}],
        [_chunk(older), _chunk(INDEXED), _chunk(older), _chunk(newer, marked=False)],
        batch_size=batch_size,
    )

    assert catalog.files["docs", "report"]["indexed_at"] == INDEXED
    assert await _search(catalog, chunks) == ["1", "3"]


def test_an_older_backup_of_unmarked_chunks_takes_the_newest_time(restore):
    started = datetime.now(UTC)

    catalog, _ = _restore(
        restore,
        [{"file_id": "report"}, {"file_id": "undated"}],
        [_chunk(INDEXED, marked=False), _chunk(INDEXED - timedelta(days=1), marked=False)],
    )

    assert catalog.files["docs", "report"]["indexed_at"] == INDEXED
    assert catalog.files["docs", "undated"]["indexed_at"] >= started


def test_a_file_replaced_during_the_restore_keeps_its_new_time(restore):
    replaced = INDEXED + timedelta(days=30)

    def replace(catalog):
        catalog.files["docs", "report"]["indexed_at"] = replaced

    catalog, _ = _restore(restore, [{"file_id": "report"}], [_chunk(INDEXED)], on_insert=replace)

    assert catalog.files["docs", "report"]["indexed_at"] == replaced


@pytest.mark.parametrize("dry_run", [False, True])
def test_an_older_backup_with_several_marked_versions_warns_per_file(restore, dry_run):
    logger = MagicMock()

    _restore(
        restore,
        [{"file_id": "report"}, {"file_id": "clean"}],
        [
            _chunk(INDEXED - timedelta(days=1)),
            _chunk(INDEXED),
            _chunk(INDEXED, file_id="clean"),
            _chunk(INDEXED, file_id="clean"),
            _chunk(INDEXED + timedelta(days=1), file_id="clean", marked=False),
        ],
        logger=logger,
        dry_run=dry_run,
    )

    (message,) = (call.args[0] for call in logger.warning.call_args_list)
    assert 'File "report" in partition "docs"' in message
    assert INDEXED.isoformat() in message


def test_a_dry_run_writes_nothing_to_the_catalog(restore):
    catalog, chunks = _restore(restore, [{"file_id": "report"}], [_chunk(INDEXED)], dry_run=True)

    assert catalog.files == {}
    assert chunks == []
