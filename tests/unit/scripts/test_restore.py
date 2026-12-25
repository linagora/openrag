from __future__ import annotations

import importlib.util
import io
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.models.chunk import Chunk, chunk_generation
from services.storage.catalog_searcher import CatalogSearcher
from services.workers.dispatcher import WorkerDispatcher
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
        self.pending = []
        self.transactions = 0
        self.begin_error = None

    @contextmanager
    def connect(self):
        yield self

    @contextmanager
    def begin(self):
        self.transactions += 1
        if self.begin_error:
            raise self.begin_error
        yield self
        self.commit()

    def execute(self, statement):
        compiled = statement.compile(dialect=postgresql.dialect())
        sql, params = str(compiled), compiled.params
        if sql.startswith("INSERT INTO files"):
            row = {"indexed_at": RESTORED, **params}
            self.files[row["partition_name"], row["file_id"]] = row
        elif sql.startswith("UPDATE files"):
            self.pending.append(params)
        result = MagicMock()
        result.first.return_value = None
        return result

    def commit(self):
        for params in self.pending:
            row = self.files[params["partition_name_1"], params["file_id_1"]]
            if row["indexed_at"] == params["indexed_at_1"]:
                row["indexed_at"] = params["indexed_at"]
        self.pending = []


def _chunk(stamp, file_id="report", marked=True):
    chunk = {"_id": 1, "partition": "docs", "file_id": file_id, "text": "t", "indexed_at": stamp.isoformat()}
    if marked:
        chunk[MARKER] = "task"
    return chunk


def _restore(restore, documents, chunks, batch_size=2, dry_run=False, logger=None, on_insert=None):
    catalog, client, added, dates = FakeCatalog(), MagicMock(), {}, {}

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
        dates=dates,
    )
    restore.read_vdb_section(
        io.StringIO("".join(json.dumps(chunk) + "\n" for chunk in chunks)),
        "collection",
        added,
        client,
        batch_size,
        logger or MagicMock(),
        catalog,
        dates,
        dry_run=dry_run,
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


@pytest.mark.parametrize("backup_time", [{"_openrag_indexed_at": INDEXED.isoformat()}, {}])
def test_a_file_replaced_during_the_restore_keeps_its_new_time(restore, backup_time):
    replaced = INDEXED + timedelta(days=30)

    def replace(catalog):
        catalog.files["docs", "report"]["indexed_at"] = replaced

    catalog, _ = _restore(restore, [{"file_id": "report", **backup_time}], [_chunk(INDEXED)], on_insert=replace)

    assert catalog.files["docs", "report"]["indexed_at"] == replaced


@pytest.mark.parametrize("dry_run", [False, True])
def test_an_older_backup_with_several_times_warns_per_file(restore, dry_run):
    logger = MagicMock()
    older, newer = INDEXED - timedelta(days=1), INDEXED + timedelta(days=1)

    _restore(
        restore,
        [{"file_id": "report"}, {"file_id": "mixed"}, {"file_id": "unmarked"}, {"file_id": "clean"}],
        [
            _chunk(older),
            _chunk(INDEXED),
            _chunk(INDEXED, file_id="mixed"),
            _chunk(newer, file_id="mixed", marked=False),
            _chunk(older, file_id="unmarked", marked=False),
            _chunk(INDEXED, file_id="unmarked", marked=False),
            _chunk(INDEXED, file_id="clean"),
            _chunk(INDEXED, file_id="clean", marked=False),
        ],
        logger=logger,
        dry_run=dry_run,
    )

    messages = [call.args[0] for call in logger.warning.call_args_list]
    expected = {"report": (older, INDEXED), "mixed": (INDEXED, newer), "unmarked": (older, INDEXED)}
    assert len(messages) == len(expected)
    for message, (file_id, found) in zip(messages, expected.items(), strict=True):
        assert f'File "{file_id}" in partition "docs"' in message
        assert f"({found[0].isoformat()}, {found[1].isoformat()})" in message
        assert f"using {INDEXED.isoformat()}." in message


@pytest.mark.parametrize("backup_time", [{"_openrag_indexed_at": INDEXED.isoformat()}, {}])
def test_the_times_are_written_in_a_new_transaction_once_the_chunks_are_in(restore, backup_time):
    started = datetime.now(UTC)
    seen = []

    catalog, _ = _restore(
        restore,
        [{"file_id": "report", **backup_time}],
        [_chunk(INDEXED)],
        on_insert=lambda catalog: seen.append((catalog.transactions, catalog.files["docs", "report"]["indexed_at"])),
    )

    ((transactions, stored_at),) = seen
    assert transactions == 0
    assert stored_at >= started
    assert catalog.transactions == 1
    assert catalog.pending == []
    assert catalog.files["docs", "report"]["indexed_at"] == INDEXED


async def test_a_file_is_not_searchable_when_the_chunks_stop_part_way(restore):
    catalogs = []

    def fail_on_second_batch(catalog):
        catalogs.append(catalog)
        if len(catalogs) == 2:
            raise RuntimeError("milvus stopped")

    chunks = [_chunk(INDEXED), _chunk(INDEXED)]
    with pytest.raises(RuntimeError, match="milvus stopped"):
        _restore(
            restore,
            [{"file_id": "report", "_openrag_indexed_at": INDEXED.isoformat()}],
            chunks,
            batch_size=1,
            on_insert=fail_on_second_batch,
        )

    assert await _search(catalogs[0], chunks[:1]) == []


def test_the_chosen_times_are_logged_before_they_are_written(restore):
    logger = MagicMock()

    def fail_later(catalog):
        catalog.begin_error = RuntimeError("catalog stopped")

    with pytest.raises(RuntimeError, match="catalog stopped"):
        _restore(
            restore,
            [{"file_id": "saved", "_openrag_indexed_at": INDEXED.isoformat()}, {"file_id": "inferred"}],
            [_chunk(INDEXED, file_id="saved"), _chunk(INDEXED + timedelta(days=1), file_id="inferred")],
            logger=logger,
            on_insert=fail_later,
        )

    assert [call.args[0] for call in logger.info.call_args_list] == [
        f'Setting the indexing time of file "saved" in partition "docs" to {INDEXED.isoformat()}',
        f'Setting the indexing time of file "inferred" in partition "docs" to '
        f"{(INDEXED + timedelta(days=1)).isoformat()}",
    ]


def test_a_dry_run_says_how_many_files_are_dated_from_their_chunks(restore):
    logger = MagicMock()

    _restore(
        restore,
        [
            {"file_id": "report"},
            {"file_id": "other"},
            {"file_id": "undated"},
            {"file_id": "new", "_openrag_indexed_at": INDEXED.isoformat()},
        ],
        [_chunk(INDEXED), _chunk(INDEXED, file_id="other", marked=False), _chunk(INDEXED, file_id="new")],
        logger=logger,
        dry_run=True,
    )

    (line,) = (call.args[0] for call in logger.info.call_args_list)
    assert "2 dated from their chunks, 1 keeping the restore time" in line


@pytest.mark.parametrize("backup_time", [{"_openrag_indexed_at": INDEXED.isoformat()}, {}])
async def test_a_copy_of_a_restored_file_keeps_its_chunks(restore, backup_time):
    catalog, chunks = _restore(restore, [{"file_id": "report", **backup_time}], [_chunk(INDEXED), _chunk(INDEXED)])
    row = catalog.files["docs", "report"]
    repo, store = MagicMock(), MagicMock()
    repo.get_file_metadata = AsyncMock(
        return_value={**row["file_metadata"], "partition": "docs", "indexed_at": row["indexed_at"].isoformat()}
    )
    repo.get_indexation_config = AsyncMock(return_value=None)
    repo.file_exists_in_partition = AsyncMock(return_value=False)
    repo.add_file_to_partition = AsyncMock(return_value=True)
    store.query_chunks_by_filter = AsyncMock(return_value=chunks)
    store.insert_entities = AsyncMock()
    dispatcher = WorkerDispatcher(
        pool=MagicMock(),
        task_state_manager=MagicMock(),
        completion_tracker=MagicMock(),
        vector_store=store,
        document_repo=repo,
        workspace_repo=MagicMock(),
        collection="default",
    )

    await dispatcher.copy_file("report", {"file_id": "copy", "partition": "other"}, "docs", user=None)

    copied = [entity for call in store.insert_entities.await_args_list for entity in call.args[0]]
    assert [(entity["file_id"], entity["partition"]) for entity in copied] == [("copy", "other")] * 2


def test_a_dry_run_writes_nothing_to_the_catalog(restore):
    catalog, chunks = _restore(restore, [{"file_id": "report"}], [_chunk(INDEXED)], dry_run=True)

    assert catalog.files == {}
    assert chunks == []
