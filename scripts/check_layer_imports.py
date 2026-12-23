"""Layer import guard for the hexagonal refactoring.

Walks every .py file under the four layer roots and flags imports that
violate the dependency rule:

    api      -> di, core                    (NOT services directly)
    di       -> core, services              (free across boundaries)
    services -> core                        (NOT api, NOT di)
    core     -> (nothing in openrag)        (pure domain)

Layer boundaries are checked only inside openrag/{core,services,api,di}/.

Inside services/, the chat steps and the capabilities reach the other
services through core's ports (core.chat.ports), never directly:

    services/chat         -> services.chat, services.capabilities
    services/capabilities -> services.capabilities

Two third-party rules apply inside openrag/ as well:

    langgraph               -> only in openrag/services/chat/graphs/
    langchain_core.messages -> not in openrag/services/
    langgraph_sdk,
    langgraph.pregel.remote,
    langchain_openai        -> nowhere in openrag/

Ray is confined to the modules listed in RAY_MODULES (#1602): only they may
import ray. A listed module that no longer imports Ray fails the guard too, so
the list stays exact; a unit test pins it, so every change to it is seen in
review. A module can also reach Ray without importing it, by calling an actor
through a handle it is given (``handle.method.remote()``, or ``.remote`` passed
on for a helper to call): outside RAY_MODULES, only the modules in
RAY_HANDLE_CALLERS may, and that list is kept exact the same way. This catches what the no-Ray acceptance test can't: a Ray call on a path
it never runs.

LangGraph only wires the chat workflows; the nodes call OpenRag's own LLM
port with OpenAI-style message dicts, never LangChain's model layer.
langgraph-sdk, the LangGraph Platform client, is loaded with langgraph
(langgraph.runtime imports its auth types), but OpenRag never calls it:
nothing imports the SDK or langgraph.pregel.remote, the remote graph built on
its client. langchain-openai is a dev dependency (the evaluation scripts under
tests/load/), absent from the image.

Absolute application imports must use the bare layer root, not ``openrag.``:
mixing the two loads distinct copies of classes such as exception types.
This import-root rule covers all Python files in openrag/, tests/, and scripts/.

Usage:
    python scripts/check_layer_imports.py

Exit code 0 on pass, 1 on any violation. Prints one line per violation:
    path/to/file.py:LINE  core -> services  (openrag.services.foo)
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OPENRAG = REPO_ROOT / "openrag"

LAYERS = ("core", "services", "api", "di")

FORBIDDEN: dict[str, set[str]] = {
    "core": {"services", "api", "di"},
    "services": {"api", "di"},
    "api": {"services"},
    "di": set(),
}


#: services/ packages whose modules may import only these services packages.
#: The chat steps and the capabilities reach the other services through core's
#: ports (core.chat.ports); di/ passes the services in.
CONFINED_SERVICES: dict[str, tuple[str, ...]] = {
    "services/chat": ("services.chat", "services.capabilities"),
    "services/capabilities": ("services.capabilities",),
}


#: The modules that may import ``ray`` (#1602), grouped by what they are. The
#: list is exact: a module that stops importing Ray leaves it (the guard fails
#: while it is listed), and a new module that imports Ray is added in review,
#: with its reason. tests/unit/test_layer_imports.py pins it, so every change
#: to it changes the test too; keeping it shrinking is review's. Importing Ray
#: is not starting it: whether a process on ``INDEXING_BACKEND=queue`` calls
#: Ray is the no-Ray acceptance test's to show (#1602).
RAY_MODULES: tuple[str, ...] = (
    # Ray's startup, which the backend switch gates (#1631).
    "api/main.py",  # the API's Ray startup and the Ray Serve launcher
    "api/mcp/server.py",  # the MCP server's Ray startup
    # Readiness and the admin actor routes, which reach Ray with either backend until #1600.
    "di/readiness.py",  # looks up the TaskStateManager
    "di/workers.py",  # the admin actor routes (api/routers/admin/cluster.py); its worker bootstrap imports no Ray
    # Metrics, imported with either backend by the modules that record them. The
    # four below record through Prometheus or Ray, whichever runs.
    "core/observability/ray_metrics.py",  # the ingestion pipeline's, imported by its modules at load
    "core/observability/_dual_backend.py",
    "core/observability/file_fence_metrics.py",
    "core/observability/inference_metrics.py",
    "core/observability/object_store_metrics.py",
    # The Ray backend: its actors, their clients and its bootstrap. Each note
    # names what loads the module from outside this list, or from a listed
    # module that is itself loaded with either backend.
    "services/inference/distributed_semaphore.py",  # by services/inference/__init__.py and runtime.py; the ConcurrencyLimiter port replaces it (#1588)
    "services/workers/indexer_pool.py",  # by di/indexing_runtime.py when the queue worker builds IndexingRuntime, which it holds
    "services/workers/stage_progress_manager.py",  # by indexer_pool.py
    "services/workers/ray_utils.py",  # by di/readiness.py, and services/orchestrators/job_service.py in a function
    "services/workers/task_cancellation.py",  # by the partition service and the embedder swap service
    "services/workers/task_state.py",  # by task_cancellation.py
    "services/workers/bootstrap.py",  # by di/container.py's partition, embedder swap and job services, in functions (#1599)
    "services/workers/dispatcher.py",  # by di/container.py's indexing service, in a function (#1599)
    "services/workers/parsers/docling_workers.py",  # by parser_dispatcher.py's Docling builder, before it checks pdf_engines
    "services/workers/parsers/marker_workers.py",  # by parser_dispatcher.py's Marker builder, before it checks pdf_engines
    "services/workers/parsers/whisper_workers.py",  # by parser_dispatcher.py's local Whisper builder
    "services/workers/task_completion.py",  # by bootstrap.py
    "services/workers/retire_indexer_generation.py",  # an operator script that retires a Ray actor generation
)

#: The modules outside RAY_MODULES that call a Ray actor through a handle given
#: to them (any read of ``.remote``, called there or not, or
#: ``getattr(method, "remote")``), without importing Ray (#1602). Kept exact like RAY_MODULES: a listed module
#: that stops calling one fails the guard, and tests/unit/test_layer_imports.py
#: pins the list. Each note names what hands the module its actor, and what
#: keeps that from happening on ``INDEXING_BACKEND=queue``.
RAY_HANDLE_CALLERS: tuple[str, ...] = (
    # The TaskStateManager, from di/container.py: passed on the Ray backend only. On the queue the service gets
    # none and reads the jobs table.
    "services/orchestrators/job_service.py",
    # submit_task_failure, called by the Ray modules (dispatcher.py, indexer_pool.py, task_cancellation.py) and
    # ray_task_state.py; the queue worker imports only its log helpers.
    "services/workers/failure_reporting.py",
    "services/workers/ray_task_state.py",  # the Ray backend's task state, built by indexer_pool.py for a Ray worker
    "services/workers/worker_lease.py",  # a Ray worker's lease on its task, kept by indexer_pool.py
)

#: Third-party modules importable only under these openrag/ sub-paths: a
#: directory, or a single .py file.
CONFINED_THIRD_PARTY: dict[str, tuple[str, ...]] = {
    "langgraph": ("services/chat/graphs",),
    "ray": RAY_MODULES,
}

#: Third-party modules a layer must not import.
BANNED_THIRD_PARTY: dict[str, tuple[str, ...]] = {
    "services": ("langchain_core.messages",),
}

#: Third-party modules nothing in openrag/ may import. langgraph_sdk is the
#: LangGraph Platform client and langgraph.pregel.remote the remote graph built
#: on it. langgraph loads the SDK anyway (langgraph.runtime imports its auth
#: types); the rule keeps OpenRag from calling it. langchain_openai is only in
#: the dev dependencies, so the image doesn't have it.
UNUSED_THIRD_PARTY: tuple[str, ...] = ("langgraph_sdk", "langgraph.pregel.remote", "langchain_openai")


def _is_module_or_submodule(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def _within(path: str, sub_path: str) -> bool:
    """Whether *path* (relative to openrag/) is the file *sub_path* or under the directory *sub_path*."""
    if sub_path.endswith(".py"):
        return path == sub_path
    return path.startswith(sub_path + "/")


def _place(sub_path: str) -> str:
    return f"openrag/{sub_path}" if sub_path.endswith(".py") else f"openrag/{sub_path}/"


def stale_confinements() -> list[str]:
    """Files CONFINED_THIRD_PARTY lists for a module that no longer import it, or no longer exist.

    A stale entry would let that module import it again unnoticed: the lists stay exact.
    """
    stale: list[str] = []
    for prefix, allowed in CONFINED_THIRD_PARTY.items():
        for sub_path in allowed:
            if not sub_path.endswith(".py"):
                continue
            path = OPENRAG / sub_path
            if not path.is_file():
                stale.append(f"{_place(sub_path)}  listed for {prefix} but missing: remove it from the list")
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except SyntaxError:
                # check_file reports it, with the line.
                continue
            if not any(_is_module_or_submodule(dotted, prefix) for _, dotted in iter_absolute_imports(tree)):
                stale.append(
                    f"{_place(sub_path)}  listed for {prefix} but no longer imports it: remove it from the list"
                )
    return stale


def iter_actor_calls(tree: ast.AST):
    """Yield the line of every read of ``.remote``, which reaches a Ray actor through a handle.

    Called on the spot (``x.m.remote(...)``, ``.options(...).remote(...)``
    included) or not: passed bare to a helper (``call(x.m.remote, timeout=1)``)
    or stored, it is the same call, made elsewhere. ``getattr(x, "remote")`` too,
    spelled so it can be checked for first. A docstring or a comment naming
    ``.remote()`` is not a read, nor is assigning an attribute of that name.

    What it doesn't see: a ``getattr`` whose name is computed, and a helper of a
    Ray module called on a handle (``worker_lease._remote_method``). Those are
    review's to catch.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr == "remote" and isinstance(node.ctx, ast.Load):
                # Where ``remote`` is written, on a chain split over several lines.
                yield node.end_lineno or node.lineno
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "remote"
        ):
            yield node.lineno


def check_ray_calls(path: Path, tree: ast.AST) -> list[str]:
    """Calls to a Ray actor outside RAY_MODULES and RAY_HANDLE_CALLERS, in an openrag/ file."""
    try:
        within = path.relative_to(OPENRAG).as_posix()
    except ValueError:
        return []
    allowed = (*CONFINED_THIRD_PARTY["ray"], *RAY_HANDLE_CALLERS)
    if any(_within(within, sub_path) for sub_path in allowed):
        return []
    rel = path.relative_to(REPO_ROOT)
    return [
        f"{rel}:{lineno}  calls a Ray actor (.remote) outside the Ray modules; "
        "list it in RAY_HANDLE_CALLERS in scripts/check_layer_imports.py, with what keeps it off the queue backend"
        for lineno in sorted(set(iter_actor_calls(tree)))
    ]


def stale_handle_callers() -> list[str]:
    """RAY_HANDLE_CALLERS entries that no longer call an actor, no longer exist, or import Ray."""
    stale: list[str] = []
    for sub_path in RAY_HANDLE_CALLERS:
        path = OPENRAG / sub_path
        if sub_path in CONFINED_THIRD_PARTY["ray"]:
            stale.append(f"{_place(sub_path)}  is in both Ray lists: keep it in RAY_MODULES only")
            continue
        if not path.is_file():
            stale.append(f"{_place(sub_path)}  listed in RAY_HANDLE_CALLERS but missing: remove it from the list")
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue
        if next(iter_actor_calls(tree), None) is None:
            stale.append(
                f"{_place(sub_path)}  listed in RAY_HANDLE_CALLERS but no longer calls an actor: remove it from the list"
            )
    return stale


def layer_of(module: str) -> str | None:
    """Return the layer name if `module` is openrag.<layer>[...] or <layer>[...], else None."""
    parts = module.split(".")
    if len(parts) >= 2 and parts[0] == "openrag" and parts[1] in LAYERS:
        return parts[1]
    if parts[0] in LAYERS:
        return parts[0]
    return None


def file_layer(path: Path) -> str | None:
    """Return the layer the file belongs to, or None if outside the four roots."""
    try:
        rel = path.relative_to(OPENRAG)
    except ValueError:
        return None
    top = rel.parts[0] if rel.parts else ""
    return top if top in LAYERS else None


def iter_imports(tree: ast.AST):
    """Yield (lineno, dotted_module) for every Import/ImportFrom node."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # relative import — resolve against the file's package later
                yield node.lineno, ("__relative__", node.level, node.module or "")
            else:
                yield node.lineno, node.module or ""


def iter_absolute_imports(tree: ast.AST):
    """Yield (lineno, dotted_name) for every absolute import, ``from`` names included.

    ``from langchain_core import messages`` yields ``langchain_core`` and
    ``langchain_core.messages``, so a submodule imported by name is caught too.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            yield node.lineno, node.module
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}"


def check_third_party(path: Path, tree: ast.AST) -> list[str]:
    """Violations of CONFINED_THIRD_PARTY / BANNED_THIRD_PARTY / UNUSED_THIRD_PARTY in an openrag/ file."""
    try:
        within = path.relative_to(OPENRAG).as_posix()
    except ValueError:
        return []
    src_layer = file_layer(path)
    rel = path.relative_to(REPO_ROOT)
    violations: list[str] = []
    seen: set[tuple[int, str]] = set()
    for lineno, dotted in iter_absolute_imports(tree):
        for prefix, allowed in CONFINED_THIRD_PARTY.items():
            if _is_module_or_submodule(dotted, prefix) and not any(_within(within, sub_path) for sub_path in allowed):
                if (lineno, prefix) not in seen:
                    seen.add((lineno, prefix))
                    places = (
                        ", ".join(_place(sub_path) for sub_path in allowed)
                        if len(allowed) <= 3
                        else f"the {len(allowed)} modules listed for it in scripts/check_layer_imports.py"
                    )
                    violations.append(f"{rel}:{lineno}  {prefix} is only allowed in {places}  ({dotted})")
        for prefix in BANNED_THIRD_PARTY.get(src_layer, ()):
            if _is_module_or_submodule(dotted, prefix) and (lineno, prefix) not in seen:
                seen.add((lineno, prefix))
                violations.append(f"{rel}:{lineno}  {src_layer} must not import {prefix}  ({dotted})")
        for prefix in UNUSED_THIRD_PARTY:
            if _is_module_or_submodule(dotted, prefix) and (lineno, prefix) not in seen:
                seen.add((lineno, prefix))
                violations.append(f"{rel}:{lineno}  {prefix} must not be imported in openrag/  ({dotted})")
    return violations


def confined_services_violation(path: Path, lineno: int, dotted: str) -> str | None:
    """The violation of CONFINED_SERVICES by *path* importing the services module *dotted*, if any."""
    within = path.relative_to(OPENRAG).as_posix()
    module = dotted.removeprefix("openrag.")
    for package, allowed in CONFINED_SERVICES.items():
        if within.startswith(package + "/") and not any(_is_module_or_submodule(module, a) for a in allowed):
            rel = path.relative_to(REPO_ROOT)
            return f"{rel}:{lineno}  {package}/ may import only {', '.join(allowed)} from services  ({dotted})"
    return None


def resolve_relative(file_path: Path, level: int, module: str) -> str:
    """Turn `from ..foo import bar` into an absolute dotted module."""
    rel = file_path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    # __init__.py sits one level shallower
    if parts[-1] == "__init__":
        parts.pop()
    # `level` dots = climb that many packages
    anchor = parts[:-level] if level <= len(parts) else []
    if module:
        anchor.extend(module.split("."))
    return ".".join(anchor)


def check_file(path: Path) -> list[str]:
    src_layer = file_layer(path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:
        return [f"{path}:{exc.lineno}  syntax error in file: {exc.msg}"]

    violations: list[str] = []
    forbidden = FORBIDDEN.get(src_layer, set())
    for lineno, entry in iter_imports(tree):
        if isinstance(entry, tuple) and entry and entry[0] == "__relative__":
            if src_layer is None:
                continue
            _, level, module = entry
            dotted = resolve_relative(path, level, module)
        else:
            dotted = entry
            if dotted == "openrag" or dotted.startswith("openrag."):
                rel = path.relative_to(REPO_ROOT)
                violations.append(f"{rel}:{lineno}  use the bare import root, not {dotted} (#885)")
                continue
        tgt_layer = layer_of(dotted)
        if src_layer == "services" and tgt_layer == "services":
            violation = confined_services_violation(path, lineno, dotted)
            if violation is not None:
                violations.append(violation)
        if tgt_layer is None or tgt_layer == src_layer:
            continue
        if tgt_layer in forbidden:
            rel = path.relative_to(REPO_ROOT)
            violations.append(f"{rel}:{lineno}  {src_layer} -> {tgt_layer}  ({dotted})")
    violations.extend(check_third_party(path, tree))
    violations.extend(check_ray_calls(path, tree))
    return violations


def main() -> int:
    if not OPENRAG.is_dir():
        print(f"error: {OPENRAG} not found", file=sys.stderr)
        return 2

    all_violations: list[str] = []
    for root in (OPENRAG, REPO_ROOT / "tests", REPO_ROOT / "scripts"):
        for path in sorted(root.rglob("*.py")):
            all_violations.extend(check_file(path))
    all_violations.extend(stale_confinements())
    all_violations.extend(stale_handle_callers())

    if all_violations:
        print("layer import violations:")
        for v in all_violations:
            print(f"  {v}")
        print(f"\n{len(all_violations)} violation(s)")
        return 1

    print("layer import guard: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
