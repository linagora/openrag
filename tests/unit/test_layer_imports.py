"""Keep application modules from loading under two import roots."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "check_layer_imports", Path(__file__).resolve().parents[2] / "scripts/check_layer_imports.py"
)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

#: The repository's own rules, read before any test replaces them.
REPO_CONFINED_THIRD_PARTY = dict(guard.CONFINED_THIRD_PARTY)
REPO_RAY_MODULES = guard.RAY_MODULES
REPO_RAY_HANDLE_CALLERS = guard.RAY_HANDLE_CALLERS


@pytest.fixture(autouse=True)
def no_listed_ray_modules(monkeypatch):
    """The tests build their own openrag/ tree: none of the repository's Ray modules is in it."""
    monkeypatch.setitem(guard.CONFINED_THIRD_PARTY, "ray", ())
    monkeypatch.setattr(guard, "RAY_HANDLE_CALLERS", ())


def test_the_repository_passes_and_its_ray_list_is_not_stale(monkeypatch):
    assert REPO_CONFINED_THIRD_PARTY["ray"] is REPO_RAY_MODULES
    monkeypatch.setitem(guard.CONFINED_THIRD_PARTY, "ray", REPO_RAY_MODULES)
    monkeypatch.setattr(guard, "RAY_HANDLE_CALLERS", REPO_RAY_HANDLE_CALLERS)

    assert guard.stale_confinements() == []
    assert guard.stale_handle_callers() == []
    assert guard.main() == 0


@pytest.mark.parametrize(
    "relative_path",
    [
        "openrag/core/utils/example.py",
        "openrag/app_front.py",
        "openrag/chainlit_api.py",
        "tests/unit/example.py",
        "scripts/example.py",
    ],
)
@pytest.mark.parametrize(
    ("source", "rejected"),
    [
        ("from openrag.core.utils.exceptions import OpenRAGError", True),
        ("import openrag.core.utils.exceptions", True),
        ("from openrag import core", True),
        ("from core.utils.exceptions import OpenRAGError", False),
        ("from .exceptions import OpenRAGError", False),
    ],
)
def test_canonical_import_root(tmp_path, monkeypatch, capsys, relative_path, source, rejected):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    guard.OPENRAG.mkdir()
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)

    assert guard.main() == (1 if rejected else 0)
    if rejected:
        assert relative_path in capsys.readouterr().out


@pytest.mark.parametrize(
    "relative_path,rejected",
    [("openrag/core/example.py", True), ("tests/example.py", False), ("scripts/example.py", False)],
)
def test_layer_boundaries_only_apply_to_application_layers(tmp_path, monkeypatch, relative_path, rejected):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    guard.OPENRAG.mkdir()
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("from services.storage import milvus_store")

    assert guard.main() == (1 if rejected else 0)


@pytest.mark.parametrize(
    ("relative_path", "source", "rejected"),
    [
        # LangGraph only wires the chat workflows.
        ("openrag/services/chat/graphs/classic.py", "from langgraph.graph import StateGraph", False),
        # A listed directory allows what is under it, not a sibling sharing its name's start.
        ("openrag/services/chat/graphs_extra.py", "from langgraph.graph import StateGraph", True),
        ("openrag/services/orchestrators/chat_service.py", "from langgraph.graph import StateGraph", True),
        ("openrag/services/chat/state.py", "import langgraph.types", True),
        ("openrag/core/chat/state.py", "from langgraph.types import Command", True),
        ("openrag/api/routers/user/chat.py", "import langgraph", True),
        ("tests/unit/services/chat/test_classic.py", "from langgraph.graph import StateGraph", False),
        # The LangGraph Platform client is never loaded, not even by the graph modules.
        ("openrag/services/chat/graphs/classic.py", "import langgraph_sdk", True),
        ("openrag/services/chat/graphs/classic.py", "from langgraph.pregel.remote import RemoteGraph", True),
        ("openrag/services/chat/graphs/classic.py", "from langgraph.pregel import remote", True),
        ("openrag/app_front.py", "from langgraph_sdk.auth import Auth", True),
        # The chat path uses OpenRag's LLM port, not LangChain's model layer.
        ("openrag/services/orchestrators/query_service.py", "from langchain_core.messages import HumanMessage", True),
        ("openrag/services/orchestrators/query_service.py", "from langchain_core import messages", True),
        ("openrag/services/inference/client.py", "import langchain_openai", True),
        ("openrag/core/models/chunk.py", "from langchain_core.documents.base import Document", False),
        # langchain-openai is a dev dependency: the image doesn't have it.
        ("openrag/core/utils/text.py", "from langchain_openai import ChatOpenAI", True),
        (
            "openrag/core/chunking/recursive.py",
            "from langchain_text_splitters import RecursiveCharacterTextSplitter",
            False,
        ),
        ("openrag/services/orchestrators/query_service.py", "from langchain_core.documents import Document", False),
    ],
)
def test_third_party_import_rules(tmp_path, monkeypatch, capsys, relative_path, source, rejected):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    guard.OPENRAG.mkdir()
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)

    assert guard.main() == (1 if rejected else 0)
    if rejected:
        assert relative_path in capsys.readouterr().out


@pytest.mark.parametrize(
    ("relative_path", "source", "rejected"),
    [
        # The chat steps and the capabilities reach the other services through core's ports.
        (
            "openrag/services/chat/classic.py",
            "from services.orchestrators.retrieval_service import RetrievalService",
            True,
        ),
        (
            "openrag/services/chat/classic.py",
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from services.orchestrators import prompt_service\n",
            True,
        ),
        ("openrag/services/chat/graphs/classic.py", "import services.orchestrators.answer_service", True),
        ("openrag/services/capabilities/scope.py", "from ..orchestrators import workspace_service", True),
        ("openrag/services/capabilities/web_search.py", "from services.websearch import WebSearchService", True),
        ("openrag/services/capabilities/retrieve.py", "from services.chat.classic import ClassicSteps", True),
        ("openrag/services/chat/classic.py", "from services.capabilities.retrieve import SourceRetriever", False),
        ("openrag/services/chat/graphs/classic.py", "from services.chat.classic import ClassicSteps", False),
        ("openrag/services/capabilities/retrieve.py", "from .web_search import WebSearch", False),
        ("openrag/services/chat/classic.py", "from core.chat.ports import DocumentRetrieval", False),
        # The rest of services/ is not confined.
        ("openrag/services/orchestrators/chat_service.py", "from services.chat.classic import ClassicWorkflow", False),
    ],
)
def test_chat_steps_import_other_services_only_through_ports(
    tmp_path, monkeypatch, capsys, relative_path, source, rejected
):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    guard.OPENRAG.mkdir()
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)

    assert guard.main() == (1 if rejected else 0)
    if rejected:
        assert relative_path in capsys.readouterr().out


@pytest.mark.parametrize(
    ("relative_path", "source", "rejected"),
    [
        ("openrag/api/main.py", "import ray", False),
        ("openrag/services/workers/parsers/marker_workers.py", "from ray.exceptions import TaskCancelledError", False),
        ("openrag/services/workers/indexing_worker.py", "import ray", True),
        ("openrag/services/workers/indexing_worker.py", "from ray.util import metrics", True),
        ("openrag/services/workers/indexing_worker.py", "def run():\n    import ray.util.state\n", True),
        # A listed file allows itself only, not its neighbours.
        ("openrag/api/main_extra.py", "import ray", True),
        ("openrag/api/main/startup.py", "import ray", True),
        # Only openrag/ is confined.
        ("tests/unit/services/workers/test_dispatcher.py", "import ray", False),
        ("scripts/ray_probe.py", "import ray", False),
        # Not Ray.
        ("openrag/services/workers/indexing_worker.py", "import rayon_like", False),
    ],
)
def test_ray_only_in_the_listed_modules(tmp_path, monkeypatch, capsys, relative_path, source, rejected):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    listed = ("api/main.py", "services/workers/parsers/marker_workers.py")
    monkeypatch.setitem(guard.CONFINED_THIRD_PARTY, "ray", listed)
    for sub_path in listed:
        (tmp_path / "openrag" / sub_path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "openrag" / sub_path).write_text("import ray\n")
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)

    assert guard.main() == (1 if rejected else 0)
    if rejected:
        out = capsys.readouterr().out
        assert relative_path in out
        assert "ray is only allowed in" in out


@pytest.mark.parametrize(
    ("source", "reason"),
    [("import asyncio\n", "no longer imports it"), (None, "missing")],
    ids=["no longer imports ray", "file removed"],
)
def test_a_listed_ray_module_that_no_longer_imports_ray_fails(tmp_path, monkeypatch, capsys, source, reason):
    """The list only shrinks: an entry nothing needs would let Ray come back unnoticed."""
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    monkeypatch.setitem(guard.CONFINED_THIRD_PARTY, "ray", ("di/readiness.py",))
    (tmp_path / "openrag" / "di").mkdir(parents=True)
    if source is not None:
        (tmp_path / "openrag" / "di" / "readiness.py").write_text(source)

    assert guard.main() == 1
    assert f"openrag/di/readiness.py  listed for ray but {reason}" in capsys.readouterr().out


def test_a_long_list_is_named_not_spelled_out(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    listed = tuple(f"services/workers/w{index}.py" for index in range(4))
    monkeypatch.setitem(guard.CONFINED_THIRD_PARTY, "ray", listed)
    (tmp_path / "openrag" / "services" / "workers").mkdir(parents=True)
    for sub_path in listed:
        (tmp_path / "openrag" / sub_path).write_text("import ray\n")
    (tmp_path / "openrag" / "services" / "workers" / "new.py").write_text("import ray\n")

    assert guard.main() == 1
    assert (
        "ray is only allowed in the 4 modules listed for it in scripts/check_layer_imports.py"
        in capsys.readouterr().out
    )


#: The list, again: any change to it (an entry leaving, coming back, added or swapped) changes this
#: set too, seen in review. A subset of the first list would let a removed entry come back unseen.
RAY_MODULES_LISTED = frozenset(
    {
        "api/main.py",
        "api/mcp/server.py",
        "di/readiness.py",
        "di/workers.py",
        "core/observability/ray_metrics.py",
        "core/observability/_dual_backend.py",
        "core/observability/file_fence_metrics.py",
        "core/observability/inference_metrics.py",
        "core/observability/object_store_metrics.py",
        "services/inference/distributed_semaphore.py",
        "services/workers/indexer_pool.py",
        "services/workers/ray_utils.py",
        "services/workers/task_cancellation.py",
        "services/workers/task_state.py",
        "services/workers/bootstrap.py",
        "services/workers/dispatcher.py",
        "services/workers/parsers/docling_workers.py",
        "services/workers/parsers/marker_workers.py",
        "services/workers/parsers/whisper_workers.py",
        "services/workers/retire_indexer_generation.py",
        "services/workers/stage_progress_manager.py",
        "services/workers/task_completion.py",
    }
)


def test_the_ray_list_names_files_only_and_changes_only_with_this_test():
    """A directory would let everything under it import Ray, unchecked by the stale-entry check, and a
    duplicate would hide from the copy, which is compared as a set."""
    assert all(sub_path.endswith(".py") for sub_path in REPO_RAY_MODULES)
    assert len(set(REPO_RAY_MODULES)) == len(REPO_RAY_MODULES)
    assert set(REPO_RAY_MODULES) == RAY_MODULES_LISTED


def test_a_listed_module_importing_only_a_lookalike_is_stale(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    monkeypatch.setitem(guard.CONFINED_THIRD_PARTY, "ray", ("di/readiness.py",))
    (tmp_path / "openrag" / "di").mkdir(parents=True)
    (tmp_path / "openrag" / "di" / "readiness.py").write_text("import rayon_like\n")

    assert guard.main() == 1
    assert "openrag/di/readiness.py  listed for ray but no longer imports it" in capsys.readouterr().out


def test_a_short_list_is_spelled_out(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    listed = tuple(f"services/workers/w{index}.py" for index in range(3))
    monkeypatch.setitem(guard.CONFINED_THIRD_PARTY, "ray", listed)
    (tmp_path / "openrag" / "services" / "workers").mkdir(parents=True)
    for sub_path in listed:
        (tmp_path / "openrag" / sub_path).write_text("import ray\n")
    (tmp_path / "openrag" / "services" / "workers" / "new.py").write_text("import ray\n")

    assert guard.main() == 1
    assert (
        "ray is only allowed in openrag/services/workers/w0.py, openrag/services/workers/w1.py, "
        "openrag/services/workers/w2.py" in capsys.readouterr().out
    )


def test_a_listed_module_that_does_not_parse_is_reported_not_raised(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    monkeypatch.setitem(guard.CONFINED_THIRD_PARTY, "ray", ("di/readiness.py",))
    (tmp_path / "openrag" / "di").mkdir(parents=True)
    (tmp_path / "openrag" / "di" / "readiness.py").write_text("import ray\ndef broken(:\n")

    assert guard.main() == 1
    out = capsys.readouterr().out
    assert "readiness.py:2  syntax error in file" in out
    assert "no longer imports it" not in out


# --- Ray reached through an actor handle, without importing Ray (#1602) -------------------------------------


def _tree(tmp_path, monkeypatch, *, ray_modules=(), handle_callers=()):
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(guard, "OPENRAG", tmp_path / "openrag")
    monkeypatch.setitem(guard.CONFINED_THIRD_PARTY, "ray", ray_modules)
    monkeypatch.setattr(guard, "RAY_HANDLE_CALLERS", handle_callers)


def _write(tmp_path, relative_path, source):
    path = tmp_path / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)


@pytest.mark.parametrize(
    ("source", "rejected"),
    [
        ("async def f(tsm):\n    return await tsm.get_state.remote('t')\n", True),
        ("def f(actor):\n    return actor.options(name='x').remote()\n", True),
        # The same call spelled so it can be checked for first.
        ("def f(tsm):\n    remote = getattr(tsm.renew, 'remote', None)\n", True),
        ("def f(tsm):\n    return getattr(tsm, 'remote')\n", True),
        # Passed on or stored, for something else to call (Ahmath on #1702).
        ("async def f(call, tsm):\n    await call(tsm.get_all_info.remote, timeout=1.0)\n", True),
        ("def f(tsm):\n    return tsm.remote\n", True),
        ("def f(tsm):\n    send = tsm.get_state.remote\n", True),
        # An attribute of that name being set is no actor.
        ("def f(o):\n    o.remote = True\n", False),
        # Naming it is not calling it.
        ('"""Awaits ``vectordb.get_user.remote()``."""\n', False),
        ("# tsm.get_state.remote()\nx = 1\n", False),
        ("def f(client):\n    return client.remote_url()\n", False),
        ("def f(o):\n    return getattr(o, 'remote_url')\n", False),
    ],
)
def test_an_actor_call_outside_the_ray_lists_is_refused(tmp_path, monkeypatch, capsys, source, rejected):
    _tree(tmp_path, monkeypatch)
    _write(tmp_path, "openrag/services/orchestrators/example.py", source)

    assert guard.main() == (1 if rejected else 0)
    if rejected:
        out = capsys.readouterr().out
        assert "openrag/services/orchestrators/example.py:" in out
        assert "calls a Ray actor (.remote) outside the Ray modules" in out


@pytest.mark.parametrize(
    ("relative_path", "rejected"),
    [
        ("openrag/services/workers/caller.py", False),  # listed as a handle caller
        ("openrag/services/workers/actor.py", False),  # a Ray module may do both
        ("openrag/services/workers/caller_extra.py", True),  # a listed file allows itself only
        ("tests/unit/test_example.py", False),  # only openrag/ is confined
        ("scripts/example.py", False),
    ],
)
def test_only_the_listed_modules_call_an_actor(tmp_path, monkeypatch, relative_path, rejected):
    _tree(
        tmp_path,
        monkeypatch,
        ray_modules=("services/workers/actor.py",),
        handle_callers=("services/workers/caller.py",),
    )
    _write(tmp_path, "openrag/services/workers/actor.py", "import ray\n\ndef f(a):\n    return a.g.remote()\n")
    _write(tmp_path, "openrag/services/workers/caller.py", "def f(a):\n    return a.g.remote()\n")
    if not (tmp_path / relative_path).exists():
        _write(tmp_path, relative_path, "def f(a):\n    return a.g.remote()\n")

    assert guard.main() == (1 if rejected else 0)


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("def f(a):\n    return a.g()\n", "no longer calls an actor"),
        (None, "missing"),
    ],
    ids=["no longer calls", "file removed"],
)
def test_a_listed_handle_caller_that_no_longer_calls_an_actor_fails(tmp_path, monkeypatch, capsys, source, reason):
    """The list only shrinks, as the Ray module list does."""
    _tree(tmp_path, monkeypatch, handle_callers=("services/workers/caller.py",))
    (tmp_path / "openrag").mkdir()
    if source is not None:
        _write(tmp_path, "openrag/services/workers/caller.py", source)

    assert guard.main() == 1
    assert f"openrag/services/workers/caller.py  listed in RAY_HANDLE_CALLERS but {reason}" in capsys.readouterr().out


def test_a_module_in_both_ray_lists_fails(tmp_path, monkeypatch, capsys):
    """A module that imports Ray belongs to RAY_MODULES: listed twice, it would stay allowed when it leaves one."""
    _tree(
        tmp_path,
        monkeypatch,
        ray_modules=("services/workers/actor.py",),
        handle_callers=("services/workers/actor.py",),
    )
    _write(tmp_path, "openrag/services/workers/actor.py", "import ray\n\ndef f(a):\n    return a.g.remote()\n")

    assert guard.main() == 1
    assert "openrag/services/workers/actor.py  is in both Ray lists" in capsys.readouterr().out


#: The list, again, as for RAY_MODULES_LISTED: any change to it changes this set too, seen in review.
RAY_HANDLE_CALLERS_LISTED = frozenset(
    {
        "services/orchestrators/job_service.py",
        "services/workers/failure_reporting.py",
        "services/workers/ray_task_state.py",
        "services/workers/worker_lease.py",
    }
)


def test_the_handle_caller_list_names_files_only_and_changes_only_with_this_test():
    assert all(sub_path.endswith(".py") for sub_path in REPO_RAY_HANDLE_CALLERS)
    assert len(set(REPO_RAY_HANDLE_CALLERS)) == len(REPO_RAY_HANDLE_CALLERS)
    assert set(REPO_RAY_HANDLE_CALLERS) == RAY_HANDLE_CALLERS_LISTED
