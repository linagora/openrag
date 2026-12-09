"""The chat completions take a conversation that ends with a message of the user,
or with the result of a tool call of the assistant that the client ran: the LLM
goes on from it (an agentic loop)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from api.dependencies import model_limits
from api.dependencies.auth import current_user, current_user_or_admin_partitions_list
from api.error_handlers import register_error_handlers
from api.routers.user import chat
from core.config.root import Settings
from di.providers import get_chat_service, get_config, get_partition_service
from fastapi import FastAPI


class RecordingChatService:
    def __init__(self) -> None:
        self.calls: dict[str, dict[str, Any]] = {}

    async def refresh_partition_configs(self) -> None:
        pass

    def resolve_chat_request(self, _partitions):
        return SimpleNamespace(endpoint_name="default")

    async def chat(self, **kwargs: Any) -> dict:
        self.calls["chat"] = kwargs
        return {"choices": [], "extra": {}}


class FakePartitionService:
    async def partition_exists(self, name: str) -> bool:
        return True


@pytest.fixture
def service() -> RecordingChatService:
    return RecordingChatService()


@pytest.fixture
def client(async_client_factory, monkeypatch, service):
    monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(chat.router, prefix="/v1")
    app.dependency_overrides[current_user] = lambda: {"id": 2, "is_admin": False}
    app.dependency_overrides[current_user_or_admin_partitions_list] = lambda: ["p"]
    app.dependency_overrides[get_chat_service] = lambda: service
    app.dependency_overrides[get_partition_service] = FakePartitionService
    app.dependency_overrides[get_config] = lambda: Settings()
    return async_client_factory(app)


TOOL_TURN = [
    {"role": "user", "content": "Reply to the last email of Claire"},
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "search_emails", "arguments": "{}"}}],
    },
    {"role": "tool", "tool_call_id": "c1", "content": "2 emails: ..."},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openrag-p", None])
async def test_a_conversation_may_end_with_a_tool_result(client, service, model):
    body = {"messages": TOOL_TURN, "stream": False}
    if model:
        body["model"] = model
    async with client:
        response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 200, response.text
    sent = service.calls["chat"]["payload"]["messages"]
    assert sent[-1] == TOOL_TURN[-1]
    assert sent[1]["tool_calls"][0]["id"] == "c1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}],
        [{"role": "user", "content": ""}],
        [{"role": "user", "content": "hello"}, {"role": "tool", "content": "2 emails: ..."}],
        [{"role": "user", "content": "hello"}, {"role": "tool", "tool_call_id": "c1"}],
    ],
)
async def test_the_last_message_is_a_non_empty_user_message_or_a_tool_result(client, messages):
    async with client:
        response = await client.post("/v1/chat/completions", json={"model": "openrag-p", "messages": messages})

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "The last message must be a non-empty user message or a tool result with its tool_call_id"
    )


@pytest.mark.asyncio
async def test_a_tool_may_return_nothing(client, service):
    messages = [*TOOL_TURN[:-1], {"role": "tool", "tool_call_id": "c1", "content": ""}]
    async with client:
        response = await client.post("/v1/chat/completions", json={"model": "openrag-p", "messages": messages})

    assert response.status_code == 200, response.text
    assert service.calls["chat"]["payload"]["messages"][-1]["content"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "status_code"),
    [
        ({"model": "openrag-p"}, 400),
        ({"metadata": {"websearch": True}}, 400),
        ({}, 200),
    ],
)
async def test_only_a_search_needs_a_user_message(client, body, status_code):
    async with client:
        response = await client.post("/v1/chat/completions", json={**body, "messages": TOOL_TURN[1:]})

    assert response.status_code == status_code, response.text


@pytest.mark.asyncio
async def test_a_search_needs_the_latest_user_message_non_empty(client):
    messages = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
        {"role": "user", "content": ""},
        *TOOL_TURN[1:],
    ]
    async with client:
        response = await client.post("/v1/chat/completions", json={"model": "openrag-p", "messages": messages})

    assert response.status_code == 400
    assert response.json()["detail"] == "A search needs the latest user message to be non-empty"


class _Catalog:
    """The catalog rows ``/static`` reads, by ``(partition, file_id)``; counts the reads."""

    def __init__(self, rows: dict, *, fail: bool = False, stall: bool = False) -> None:
        self.rows, self.fail, self.stall, self.reads = rows, fail, stall, []
        self.cancelled = asyncio.Event()

    async def get_file_metadata(self, file_id, partition):
        self.reads.append((partition, file_id))
        if self.fail:
            raise ConnectionError("catalog down")
        if self.stall:
            try:
                await asyncio.Event().wait()  # a lookup that never answers
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        return self.rows.get((partition, file_id))


def _request(store, catalog):
    container = SimpleNamespace(upload_store=store, conversion_service=catalog)
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
        url_for=lambda name, extract_id: f"https://host/{name}/{extract_id}",
    )


def _doc(file_id: str, **metadata):
    return SimpleNamespace(metadata={"_id": f"chunk-{file_id}", "partition": "p", "file_id": file_id, **metadata})


async def _links(request, docs) -> dict:
    return _links_of(await chat._source_preparer(request)(docs, []))


def _links_of(links: list) -> dict:
    return {link["chunk"]["file_id"]: link.get("file_url") for link in links}


async def test_a_source_s_file_url_follows_its_catalog_row_not_its_chunk(tmp_path):
    from core.utils import object_keys
    from services.storage.fs_object_store import FsObjectStore

    store = FsObjectStore(tmp_path / "data")
    kept = object_keys.original_key("p", "kept", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(kept, b"%PDF")
    upload = object_keys.upload_key(object_keys.new_upload_id(), ".pdf")
    other_kept = object_keys.original_key("p", "deleted", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(other_kept, b"%PDF")
    catalog = _Catalog({("p", "kept"): {"object_key": kept}, ("p", "deleted"): {"object_key": upload}})

    links = await _links(
        _request(store, catalog),
        # Each chunk names the other key than its row: the row decides, as for /static.
        [_doc("kept", source="a.pdf", object_key=upload), _doc("deleted", source="b.pdf", object_key=other_kept)],
    )

    assert links == {"kept": "https://host/download_source/chunk-kept", "deleted": None}


async def test_a_source_whose_original_is_gone_gets_no_file_url(tmp_path):
    from core.utils import object_keys
    from services.storage.fs_object_store import FsObjectStore

    store = FsObjectStore(tmp_path / "data")
    source_key = object_keys.original_key("p", "source", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(source_key, b"%PDF")
    catalog = _Catalog(
        {
            # Uploaded before the store and deleted once indexed.
            ("p", "older"): {"source": store.source_for(object_keys.legacy_key("1713700000000_a1b2_a.pdf"))},
            # Copied as its source was deleted: it names the source's original.
            ("p", "copy"): {"object_key": source_key},
        }
    )

    links = await _links(_request(store, catalog), [_doc("older", source="a.pdf"), _doc("copy", source="b.pdf")])

    assert links == {"older": None, "copy": None}


async def test_each_file_s_original_is_checked_once_per_request(tmp_path):
    from services.storage.fs_object_store import FsObjectStore

    catalog = _Catalog({})
    prepare = chat._source_preparer(_request(FsObjectStore(tmp_path / "data"), catalog))

    await prepare([_doc("a", source="a.pdf"), _doc("a", source="a.pdf"), _doc("b", source="b.pdf")], [])
    # The retrieved sources, read after the answer's, share its checks.
    await prepare([_doc("a", source="a.pdf"), _doc("c", source="c.pdf")], [])

    assert sorted(catalog.reads) == [("p", "a"), ("p", "b"), ("p", "c")]


async def test_a_source_naming_no_file_gets_no_file_url(tmp_path):
    from services.storage.fs_object_store import FsObjectStore

    request = _request(FsObjectStore(tmp_path / "data"), _Catalog({}))
    links = await chat._source_preparer(request)([SimpleNamespace(metadata={"_id": "x", "source": "a.pdf"})], [])

    assert "file_url" not in links[0]


async def test_a_failed_check_keeps_the_file_url(tmp_path):
    from services.storage.fs_object_store import FsObjectStore

    links = await _links(
        _request(FsObjectStore(tmp_path / "data"), _Catalog({}, fail=True)), [_doc("a", source="a.pdf")]
    )

    assert links == {"a": "https://host/download_source/chunk-a"}


async def test_without_a_container_every_source_keeps_its_file_url():
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(container=None)),
        url_for=lambda name, extract_id: f"https://host/{name}/{extract_id}",
    )

    assert await _links(request, [_doc("a", source="/data/uploads/x.pdf")]) == {
        "a": "https://host/download_source/chunk-a"
    }


async def test_a_failed_check_is_not_run_again_for_the_retrieved_sources(tmp_path):
    from services.storage.fs_object_store import FsObjectStore

    catalog = _Catalog({}, fail=True)
    prepare = chat._source_preparer(_request(FsObjectStore(tmp_path / "data"), catalog))

    answer = await prepare([_doc("a", source="a.pdf")], [])
    retrieved = await prepare([_doc("a", source="a.pdf"), _doc("b", source="b.pdf")], [])

    assert catalog.reads == [("p", "a"), ("p", "b")]
    assert [link["file_url"] for link in answer + retrieved] == [
        "https://host/download_source/chunk-a",
        "https://host/download_source/chunk-a",
        "https://host/download_source/chunk-b",
    ]


class _StreamingChatService(RecordingChatService):
    """Builds its sources once the search is done, then streams the answer, as the classic workflow does."""

    async def chat_stream(self, *, prepare_sources, **_kwargs):
        sources = await prepare_sources([_doc("a", source="a.pdf")], [])
        retrieved = await prepare_sources([_doc("a", source="a.pdf")], [])
        yield f"data: {json.dumps({'sources': sources, 'retrieved': retrieved})}\n\n"


async def test_a_stalled_check_doesn_t_hold_the_answer_back(async_client_factory, monkeypatch, tmp_path):
    from services.storage.fs_object_store import FsObjectStore

    monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})
    monkeypatch.setattr(chat, "_ORIGINAL_CHECKS_DEADLINE_SECONDS", 0.05)
    catalog = _Catalog({}, stall=True)
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(chat.router, prefix="/v1")
    # The routes the links name.
    app.add_api_route("/extract/{extract_id}", lambda extract_id: None, name="get_extract")
    app.add_api_route("/static/{extract_id}", lambda extract_id: None, name="download_source")
    app.state.container = SimpleNamespace(upload_store=FsObjectStore(tmp_path / "data"), conversion_service=catalog)
    app.dependency_overrides[current_user] = lambda: {"id": 2, "is_admin": False}
    app.dependency_overrides[current_user_or_admin_partitions_list] = lambda: ["p"]
    app.dependency_overrides[get_chat_service] = _StreamingChatService
    app.dependency_overrides[get_partition_service] = FakePartitionService
    app.dependency_overrides[get_config] = lambda: Settings()

    async with async_client_factory(app) as client:
        # Bounded: an answer waiting on the stalled lookup fails here, it doesn't hang.
        response = await asyncio.wait_for(
            client.post(
                "/v1/chat/completions",
                json={"model": "openrag-p", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            ),
            timeout=5,
        )

    assert response.status_code == 200, response.text
    sent = json.loads(response.text.removeprefix("data: "))
    # The answer went on past the deadline, with the link the check couldn't settle.
    assert sent["sources"][0]["file_url"] == sent["retrieved"][0]["file_url"]
    assert sent["sources"][0]["file_url"].endswith("/static/chunk-a")
    # Checked once in the request, and the stalled lookup was given up.
    assert catalog.reads == [("p", "a")]
    await asyncio.wait_for(catalog.cancelled.wait(), timeout=5)


class _UnwindingCatalog:
    """A lookup that, once cancelled, still finishes its I/O before it unwinds, as the filesystem store does."""

    def __init__(self) -> None:
        self.reads, self.release = [], asyncio.Event()

    async def get_file_metadata(self, file_id, partition):
        self.reads.append((partition, file_id))
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            await self.release.wait()
            raise
        return None


async def test_the_checks_in_flight_are_capped_for_the_whole_request(monkeypatch, tmp_path):
    from services.storage.fs_object_store import FsObjectStore

    monkeypatch.setattr(chat, "_ORIGINAL_CHECKS_IN_FLIGHT", 1)
    monkeypatch.setattr(chat, "_ORIGINAL_CHECKS_DEADLINE_SECONDS", 0.05)
    catalog = _UnwindingCatalog()
    prepare = chat._source_preparer(_request(FsObjectStore(tmp_path / "data"), catalog))

    await prepare([_doc("a", source="a.pdf")], [])
    # The retrieved sources' check waits for the slot the answer's late check still holds.
    links = _links_of(await prepare([_doc("b", source="b.pdf")], []))

    assert catalog.reads == [("p", "a")]
    assert links == {"b": "https://host/download_source/chunk-b"}
    catalog.release.set()
    await asyncio.sleep(0.01)  # the given-up checks unwind before the loop closes
