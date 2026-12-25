"""The chart's queue backend (#1589): a worker Deployment per lane, and nothing of Ray's.

``indexing.backend`` decides what the chart deploys. With ``queue`` the API and
the workers read one ConfigMap, share the volumes and divide the model budgets
and the Postgres connections, so most of what can go wrong shows only at run
time, on a cluster: the chart refuses it at render instead.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
from pathlib import Path
from textwrap import indent
from types import SimpleNamespace

import pytest
import yaml
from core.config.infrastructure import RDBConfig

ROOT = Path(__file__).resolve().parents[3]
CHART_DIR = ROOT / "infra" / "charts" / "openrag-stack"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")
pytestmark = pytest.mark.skipif(HELM is None, reason="Helm is not installed")

TEMPLATES = (
    "_helpers.tpl",
    "configmap-env.yaml",
    "datastore-metrics.yaml",
    "indexing-workers.yaml",
    "openrag.yaml",
    "raycluster.yaml",
    "secrets-env.yaml",
)
FERNET_KEY = base64.urlsafe_b64encode(bytes(32)).decode()
BASE = {
    "postgresql": {"auth": {"password": "a-long-generated-password"}},
    "minioCredentials": {"accessKey": "generated", "secretKey": "another-long-generated-one"},
    "env": {"secrets": {"AUTH_TOKEN": "a-generated-token"}},
}
QUEUE = {"indexing": {"backend": "queue"}, "env": {"secrets": {"INDEXING_SECRETS_KEY": FERNET_KEY}}}
RAY = {"indexing": {"backend": "ray"}}
S3 = {"uploadStore": {"type": "s3", "s3": {"bucket": "uploads"}}}
WORKER = "openrag-indexing-worker-cpu"
#: Each GPU lane: its key under indexing.workers, --lane, PDFLOADER and the setting of its engine's slots.
GPU_LANES = [
    pytest.param("gpuMarker", "gpu-marker", "MarkerLoader", "MARKER_MAX_PROCESSES", id="marker"),
    pytest.param("gpuDocling", "gpu-docling", "DoclingLoader", "DOCLING_MAX_TASKS_PER_WORKER", id="docling"),
]


def _merge(base: dict, extra: dict) -> dict:
    merged = dict(base)
    for key, value in extra.items():
        merged[key] = _merge(merged[key], value) if isinstance(value, dict) and key in merged else value
    return merged


def _cpu(**settings) -> dict:
    return {"indexing": {"workers": {"cpu": settings}}}


def _gpu(key: str, **settings) -> dict:
    return {"indexing": {"workers": {key: {"replicas": 1, **settings}}}}


def _postgres(**settings) -> dict:
    return {"indexing": {"postgres": settings}}


def _worker_monitor(**settings) -> dict:
    return {"indexing": {"workers": {"metrics": {"podMonitor": settings}}}}


def _config(**settings) -> dict:
    return {"env": {"config": settings}}


def _helm(tmp_path: Path, *values: dict, args: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    chart = tmp_path / "openrag-stack"
    templates = chart / "templates"
    templates.mkdir(parents=True, exist_ok=True)
    shutil.copy(CHART_DIR / "values.yaml", chart / "values.yaml")
    for name in TEMPLATES:
        shutil.copy(CHART_DIR / "templates" / name, templates / name)
    notes = (CHART_DIR / "templates" / "NOTES.txt").read_text(encoding="utf-8")
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: openrag-stack\nversion: 0.0.0\n", encoding="utf-8")
    if args:
        # `helm template` never prints NOTES.txt, so it is rendered under a second name.
        (templates / "notes-under-test.yaml").write_text("notes: |\n" + indent(notes, "  "), encoding="utf-8")
    merged = BASE
    for value in values:
        merged = _merge(merged, value)
    values_file = tmp_path / "override.yaml"
    values_file.write_text(yaml.safe_dump(merged), encoding="utf-8")
    command = [HELM, "template", "test", str(chart), "-f", str(values_file), *args]
    return subprocess.run(command, check=False, capture_output=True, text=True)


def _render(tmp_path: Path, *values: dict) -> dict[tuple[str, str], dict]:
    result = _helm(tmp_path, *values)
    assert result.returncode == 0, result.stderr
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in yaml.safe_load_all(result.stdout) if doc}


def _refused(tmp_path: Path, *values: dict) -> str:
    result = _helm(tmp_path, *values)
    assert result.returncode != 0, "the chart rendered"
    return result.stderr


def _notes(tmp_path: Path, *values: dict) -> str:
    result = _helm(tmp_path, *values, args=("-s", "templates/notes-under-test.yaml"))
    assert result.returncode == 0, result.stderr
    return yaml.safe_load(result.stdout)["notes"]


def _pod(documents: dict, name: str) -> dict:
    return documents["Deployment", name]["spec"]["template"]["spec"]


def _env(pod: dict) -> dict:
    return {entry["name"]: entry.get("value") for entry in pod["containers"][0].get("env", [])}


def _volumes(pod: dict) -> set[str]:
    mounted = {mount["name"] for mount in pod["containers"][0]["volumeMounts"]}
    assert mounted == {volume["name"] for volume in pod["volumes"]}
    return mounted


# --- what each backend renders -----------------------------------------------------


def test_ray_is_the_default_and_renders_no_worker(tmp_path):
    documents = _render(tmp_path)

    assert ("Deployment", WORKER) not in documents
    assert not any(kind == "PodDisruptionBudget" for kind, _ in documents)
    data = documents["ConfigMap", "openrag-env"]["data"]
    assert "INDEXING_BACKEND" not in data
    assert "FILE_FENCES" not in data
    assert "RAY_DASHBOARD_PORT" in data
    assert "initContainers" not in _pod(documents, "openrag-openrag")


def test_the_queue_renders_nothing_of_rays(tmp_path):
    documents = _render(tmp_path, QUEUE)

    assert not any(kind in ("RayCluster", "PodMonitor") for kind, _ in documents)
    data = documents["ConfigMap", "openrag-env"]["data"]
    assert [key for key in data if "RAY" in key] == []
    assert data["INDEXING_BACKEND"] == "queue"
    assert data["FILE_FENCES"] == "postgres"
    assert data["AUDIOLOADER"] == "OpenAIAudioLoader"
    for name in ("openrag-openrag", WORKER):
        pod = _pod(documents, name)
        assert [key for key in _env(pod) if "RAY" in key] == []
        assert "ray" not in str(pod["containers"][0].get("ports", []))


def test_bundled_monitoring_scrapes_the_workers_and_no_ray(tmp_path):
    documents = _render(tmp_path, QUEUE, {"monitoring": {"bundled": True}, "env": {"secrets": {"METRICS_TOKEN": "t"}}})
    assert [name for kind, name in documents if kind == "PodMonitor"] == [WORKER]
    [endpoint] = documents["PodMonitor", WORKER]["spec"]["podMetricsEndpoints"]
    assert endpoint["authorization"]["credentials"] == {"name": "openrag-env-secrets", "key": "METRICS_TOKEN"}


def test_the_queue_settings_are_what_the_app_accepts(tmp_path, monkeypatch):
    """The rendered env, through the app's own loader and the checks the API and the workers make at startup."""
    from core.config import indexing_backend
    from core.config.loader import load_config
    from di.indexing_worker import check_settings, worker_settings

    documents = _render(tmp_path, QUEUE)
    for name in [name for name in os.environ if name.startswith(("RAY_", "POSTGRES_"))]:
        monkeypatch.delenv(name)
    rendered = {
        **documents["ConfigMap", "openrag-env"]["data"],
        **documents["Secret", "openrag-env-secrets"]["stringData"],
        **_env(_pod(documents, WORKER)),
    }
    for name, value in rendered.items():
        monkeypatch.setenv(name, value)
    # raising=False: the flag goes away once the app accepts the queue (#1602).
    monkeypatch.setattr(indexing_backend, "QUEUE_DISPATCHER_AVAILABLE", True, raising=False)

    settings = load_config()
    indexing_backend.check_indexing_backend(settings)
    check_settings(worker_settings(settings))
    assert (settings.rdb.pool_min_size, settings.rdb.pool_max_size) == (1, 8)
    assert settings.semaphore.limiter_pods == 2


# --- the worker --------------------------------------------------------------------


def test_the_worker_command_is_one_the_worker_parses(tmp_path):
    from di.indexing_worker import parse_args

    args = _pod(_render(tmp_path, QUEUE, _cpu(concurrency=6)), WORKER)["containers"][0]["args"]

    assert args[:6] == ["uv", "run", "--no-dev", "--no-sync", "-m", "di.indexing_worker"]
    parsed = parse_args(args[6:])
    assert (parsed.lane, parsed.concurrency, parsed.shutdown_grace) == (["cpu"], 6, 25.0)


def test_the_pod_monitor_scrapes_the_port_the_worker_serves(tmp_path):
    from di.indexing_worker import parse_args

    assert ("PodMonitor", WORKER) not in _render(tmp_path, QUEUE)

    monitor = _worker_monitor(enabled=True, labels={"release": "prometheus"}, bearerTokenFromSecret=True)
    peers = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}}}]
    documents = _render(tmp_path, QUEUE, monitor, {"networkPolicy": {"metricsFrom": peers}})
    container = _pod(documents, WORKER)["containers"][0]
    pod_labels = documents["Deployment", WORKER]["spec"]["template"]["metadata"]["labels"]
    served = parse_args(container["args"][6:]).metrics_port

    rendered = documents["PodMonitor", WORKER]
    assert rendered["metadata"]["labels"]["release"] == "prometheus"
    assert rendered["spec"]["selector"]["matchLabels"] == pod_labels
    [endpoint] = rendered["spec"]["podMetricsEndpoints"]
    assert container["ports"] == [{"name": endpoint["port"], "containerPort": served}]
    assert endpoint["path"] == "/metrics"
    assert endpoint["authorization"]["credentials"]["key"] == "METRICS_TOKEN"

    policy = documents["NetworkPolicy", f"{WORKER}-metrics"]["spec"]
    assert policy["podSelector"]["matchLabels"] == pod_labels
    assert policy["ingress"] == [{"from": peers, "ports": [{"port": served, "protocol": "TCP"}]}]


def test_the_notes_warn_about_a_pod_monitor_without_labels(tmp_path):
    warning = "indexing.workers.metrics.podMonitor.labels is empty"
    assert warning in _notes(tmp_path, QUEUE, _worker_monitor(enabled=True))
    assert warning not in _notes(tmp_path, QUEUE, _worker_monitor(enabled=True, labels={"release": "prometheus"}))


def test_a_worker_monitor_without_the_queue_is_refused(tmp_path):
    assert "requires indexing.backend queue" in _refused(tmp_path, _worker_monitor(enabled=True))


@pytest.mark.parametrize("grace", [0, 25, 120, 600])
def test_kubernetes_waits_as_long_as_compose_for_a_worker_to_stop(tmp_path, grace):
    """Compose's budget is checked against the worker's own constants (test_compose_indexing_worker)."""
    compose = yaml.safe_load((ROOT / "infra/compose/docker-compose.yaml").read_text(encoding="utf-8"))
    service = compose["services"]["indexing-worker-cpu"]
    compose_grace = int(service["command"][service["command"].index("--shutdown-grace") + 1])
    after_grace = int(service["stop_grace_period"].removesuffix("s")) - compose_grace

    workers = {"indexing": {"workers": {"shutdownGraceSeconds": grace}}}
    documents = _render(tmp_path, QUEUE, workers, _gpu("gpuMarker"), _gpu("gpuDocling"))
    for name in (WORKER, "openrag-indexing-worker-gpu-marker", "openrag-indexing-worker-gpu-docling"):
        assert _pod(documents, name)["terminationGracePeriodSeconds"] >= grace + after_grace
        spec = documents["Deployment", name]["spec"]
        assert spec["minReadySeconds"] > grace
        # Kubernetes refuses a deadline (600 by default) that isn't above minReadySeconds.
        assert spec["progressDeadlineSeconds"] >= spec["minReadySeconds"] + 600


def test_the_worker_runs_as_the_api_does_and_without_a_gpu(tmp_path):
    documents = _render(tmp_path, QUEUE, {"openrag": {"serviceAccountName": "openrag-sa"}})
    api, worker = _pod(documents, "openrag-openrag"), _pod(documents, WORKER)

    for field in ("securityContext", "serviceAccountName", "automountServiceAccountToken"):
        assert worker[field] == api[field]
    assert worker["securityContext"]["runAsNonRoot"] is True
    for container in (*worker["initContainers"], *worker["containers"]):
        assert container["image"] == api["containers"][0]["image"]
        assert container["securityContext"]["allowPrivilegeEscalation"] is False
        assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
        assert "nvidia.com/gpu" not in str(container["resources"])


def test_the_worker_parses_under_the_apis_runtime_class_unless_told_otherwise(tmp_path):
    def runtime_class(*values: dict) -> str | None:
        return _pod(_render(tmp_path, QUEUE, *values), WORKER).get("runtimeClassName")

    sandboxed = {"openrag": {"runtimeClassName": "gvisor"}}
    assert runtime_class() is None
    assert runtime_class(sandboxed) == "gvisor"
    assert runtime_class(sandboxed, _cpu(runtimeClassName="kata")) == "kata"
    assert runtime_class(sandboxed, _cpu(runtimeClassName="")) is None


def test_the_api_asks_for_no_gpu_with_the_queue(tmp_path):
    """It parses nothing: with a GPU request, each rollout would wait for a free one."""
    gpu = {"nvidia.com/gpu": 1, "nvidia.com/gpu.shared": 1, "nvidia.com/mig-1g.10gb": 1}
    for values in ((), ({"openrag": {"resources": {"requests": gpu, "limits": gpu}}},)):
        pod = _pod(_render(tmp_path, QUEUE, *values), "openrag-openrag")
        for container in (*pod["initContainers"], *pod["containers"]):
            assert "nvidia.com/" not in str(container["resources"])
            assert container["resources"]["requests"] == {"cpu": "4", "memory": "16Gi"}

    [api] = _pod(_render(tmp_path, RAY), "openrag-openrag")["containers"]
    for kind in ("requests", "limits"):
        assert api["resources"][kind]["nvidia.com/gpu"] == 1


def test_the_disruption_budget_selects_the_worker_and_never_blocks_a_drain(tmp_path):
    documents = _render(tmp_path, QUEUE)
    spec = documents["PodDisruptionBudget", WORKER]["spec"]
    labels = documents["Deployment", WORKER]["spec"]["template"]["metadata"]["labels"]

    assert spec["maxUnavailable"] == 1
    assert spec["selector"]["matchLabels"] == labels
    api = documents["Service", "openrag-openrag"]["spec"]["selector"]
    assert api != labels, "the API's Service would send requests to the workers"


def test_placement_env_and_volumes_reach_the_worker(tmp_path):
    documents = _render(
        tmp_path,
        QUEUE,
        _cpu(
            nodeSelector={"pool": "cpu"},
            tolerations=[{"key": "indexing", "operator": "Exists"}],
            extraEnv=[{"name": "SSL_CERT_FILE", "value": "/ca/bundle.pem"}],
            extraVolumes=[{"name": "ca", "configMap": {"name": "ca"}}],
            extraVolumeMounts=[{"name": "ca", "mountPath": "/ca"}],
        ),
    )
    pod = _pod(documents, WORKER)

    assert pod["nodeSelector"] == {"pool": "cpu"}
    assert pod["tolerations"] == [{"key": "indexing", "operator": "Exists"}]
    assert _env(pod)["SSL_CERT_FILE"] == "/ca/bundle.pem"
    assert "ca" in _volumes(pod)
    # The sync downloads the packages, so it needs the CA as well.
    [sync] = pod["initContainers"]
    assert {"name": "SSL_CERT_FILE", "value": "/ca/bundle.pem"} in sync["env"]
    assert {"name": "ca", "mountPath": "/ca"} in sync["volumeMounts"]


def test_a_changed_secret_or_setting_rolls_the_workers(tmp_path):
    def annotations(*values: dict) -> dict:
        documents = _render(tmp_path, QUEUE, *values)
        return documents["Deployment", WORKER]["spec"]["template"]["metadata"]["annotations"]

    before = annotations()
    assert annotations({"env": {"secrets": {"API_KEY": "rotated"}}})["checksum/secret"] != before["checksum/secret"]
    assert annotations(_config(CHUNKER="x"))["checksum/config"] != before["checksum/config"]


def test_vault_restarts_the_workers_with_the_api(tmp_path):
    vault = {"env": {"secretsProvider": {"type": "vaultStaticSecret"}}}

    def targets(*values: dict) -> list[str]:
        documents = _render(tmp_path, *values)
        spec = documents["VaultStaticSecret", "openrag-env-secrets"]["spec"]
        return [target["name"] for target in spec["rolloutRestartTargets"]]

    assert WORKER in targets(QUEUE, vault)
    assert "openrag-indexing-worker-gpu-marker" not in targets(QUEUE, vault)
    every_lane = targets(QUEUE, vault, _gpu("gpuMarker"), _gpu("gpuDocling"))
    assert {WORKER, "openrag-indexing-worker-gpu-marker", "openrag-indexing-worker-gpu-docling"} <= set(every_lane)
    assert WORKER not in targets(vault)


# --- the GPU lanes -----------------------------------------------------------------


def test_no_gpu_lane_is_deployed_unless_asked_for(tmp_path):
    workers = [name for kind, name in _render(tmp_path, QUEUE) if kind == "Deployment" and "indexing-worker" in name]
    assert workers == [WORKER]
    # A GPU lane belongs to the queue: with Ray the parsers are Ray's.
    assert not [name for _, name in _render(tmp_path, RAY, _gpu("gpuMarker")) if "indexing-worker" in name]


@pytest.mark.parametrize(("key", "lane", "loader", "slots"), GPU_LANES)
def test_a_gpu_lane_runs_a_worker_of_its_own(tmp_path, key, lane, loader, slots):
    from di.indexing_worker import parse_args

    name = f"openrag-indexing-worker-{lane}"
    placement = {
        "nodeSelector": {"gpu-role": "serving"},
        "tolerations": [{"key": "nvidia.com/gpu", "operator": "Exists"}],
        "runtimeClassName": "nvidia",
        "affinity": {"podAntiAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [{"weight": 1}]}},
    }
    monitor = _worker_monitor(enabled=True)
    peers = {"networkPolicy": {"metricsFrom": [{"podSelector": {}}]}}
    documents = _render(tmp_path, QUEUE, _gpu(key, **placement), _config(PDFLOADER=loader), monitor, peers)
    pod = _pod(documents, name)
    [container] = pod["containers"]

    # No --concurrency: the lane runs as many jobs as its engine has slots.
    assert parse_args(container["args"][6:]).lane == [lane]
    assert "--concurrency" not in container["args"]
    for kind in ("requests", "limits"):
        assert container["resources"][kind]["nvidia.com/gpu"] == 1
    assert {field: pod[field] for field in placement} == placement
    # A rollout never waits for a second GPU.
    assert documents["Deployment", name]["spec"]["strategy"]["rollingUpdate"]["maxSurge"] == 0

    assert "dshm" in _volumes(pod)
    assert {"name": "dshm", "mountPath": "/dev/shm"} in container["volumeMounts"]
    assert {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "4Gi"}} in pod["volumes"]

    # Everything a lane gets, it gets for its own pods.
    labels = documents["Deployment", name]["spec"]["template"]["metadata"]["labels"]
    for kind in ("PodDisruptionBudget", "PodMonitor"):
        assert documents[kind, name]["spec"]["selector"]["matchLabels"] == labels
    assert documents["NetworkPolicy", f"{name}-metrics"]["spec"]["podSelector"]["matchLabels"] == labels
    assert labels != documents["Deployment", WORKER]["spec"]["template"]["metadata"]["labels"]


def test_a_gpu_lanes_shm_is_what_was_asked_for(tmp_path):
    def pod(size: str) -> dict:
        return _pod(_render(tmp_path, QUEUE, _gpu("gpuMarker", shmSize=size)), "openrag-indexing-worker-gpu-marker")

    assert {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "9Gi"}} in pod("9Gi")["volumes"]
    # Blank keeps the container runtime's own.
    assert "dshm" not in _volumes(pod(""))


@pytest.mark.parametrize(("key", "lane", "loader", "slots"), GPU_LANES)
def test_a_gpu_lane_gets_the_slots_the_chart_checked(tmp_path, key, lane, loader, slots):
    def pinned(*values: dict) -> list[str]:
        [container] = _pod(_render(tmp_path, *values), f"openrag-indexing-worker-{lane}")["containers"]
        return [entry["value"] for entry in container["env"] if entry["name"] == slots]

    # The Secret could hold another value: a container's env wins over it.
    unread = {"indexing": {"backend": "queue"}, "env": {"existingSecret": "platform-env"}}
    default = {"gpuMarker": "4", "gpuDocling": "2"}[key]
    assert pinned(unread, _gpu(key)) == [default]
    assert pinned(unread, _gpu(key), _config(**{slots: "3"})) == ["3"]
    assert pinned(QUEUE, _gpu(key), {"env": {"secrets": {slots: "5"}}}) == ["5"]
    assert pinned(QUEUE, _gpu(key, extraEnv=[{"name": slots, "value": "1"}])) == ["1"]
    # The app stops on a blank number, and Kubernetes doesn't render templates.
    assert pinned(QUEUE, _gpu(key, extraEnv=[{"name": slots, "value": " "}])) == ["2"]
    assert pinned(QUEUE, _gpu(key, extraEnv=[{"name": slots, "value": "{{ 3 }}"}])) == ["3"]
    documents = _render(
        tmp_path, QUEUE, _gpu(key, extraEnv=[{"name": slots, "value": "1"}, {"name": "A", "value": "b"}])
    )
    assert _env(_pod(documents, f"openrag-indexing-worker-{lane}"))["A"] == "b"
    assert slots not in _env(_pod(_render(tmp_path, QUEUE), WORKER))


@pytest.mark.parametrize(("key", "lane", "loader", "slots"), GPU_LANES)
def test_the_chart_and_the_app_agree_on_a_gpu_lane(tmp_path, key, lane, loader, slots):
    """The loader that sends files to the lane, and the setting its engine's slots come from."""
    from core.config.loader import _ENV_OVERRIDES
    from services.workers.parsers.routing import lane_for

    settings = SimpleNamespace(loader=SimpleNamespace(file_loaders=SimpleNamespace(pdf=loader)))
    assert lane_for("report.pdf", None, None, settings) == lane
    assert lane_for("mail.eml", None, None, settings) == lane
    assert slots in {name for name, *_ in _ENV_OVERRIDES}


@pytest.mark.parametrize(("key", "lane", "loader", "slots"), GPU_LANES)
def test_a_pdf_loader_whose_lane_has_no_worker_is_refused(tmp_path, key, lane, loader, slots):
    error = _refused(tmp_path, QUEUE, _config(PDFLOADER=loader))
    assert f"to the {lane} lane, but indexing.workers.{key}.replicas is 0" in error
    assert "PDFLOADER is" in _refused(tmp_path, QUEUE, {"env": {"secrets": {"PDFLOADER": loader}}})
    # The other lane's worker doesn't serve it.
    other = "gpuDocling" if key == "gpuMarker" else "gpuMarker"
    assert f"to the {lane} lane" in _refused(tmp_path, QUEUE, _config(PDFLOADER=loader), _gpu(other))
    _render(tmp_path, QUEUE, _config(PDFLOADER=loader), _gpu(key))
    # With Ray, the parser needs no lane.
    _render(tmp_path, RAY, _config(PDFLOADER=loader))


@pytest.mark.parametrize(("key", "lane", "loader", "slots"), GPU_LANES)
def test_a_gpu_lanes_pool_must_exceed_its_engines_slots(tmp_path, key, lane, loader, slots):
    refused = f"indexing.workers.{key}.postgresPoolMaxSize is 6 for 6 jobs at once"
    assert refused in _refused(tmp_path, QUEUE, _gpu(key), _config(**{slots: "6"}))
    # The lane's own value is what its pods read.
    own = [{"name": slots, "value": "6"}]
    assert refused in _refused(tmp_path, QUEUE, _gpu(key, extraEnv=own))
    _render(tmp_path, QUEUE, _gpu(key, extraEnv=[{"name": slots, "value": "5"}]), _config(**{slots: "6"}))
    assert f"{slots} is 0; set at least 1" in _refused(tmp_path, QUEUE, _gpu(key), _config(**{slots: "0"}))

    source = [{"name": slots, "valueFrom": {"configMapKeyRef": {"name": "sizes", "key": "slots"}}}]
    assert f"extraEnv sets {slots} from a valueFrom" in _refused(tmp_path, QUEUE, _gpu(key, extraEnv=source))


def test_every_lane_counts_in_what_the_pods_share_out(tmp_path):
    both = (_gpu("gpuMarker"), _gpu("gpuDocling"))
    # The three lanes fit PostgreSQL's default of 100 connections: 40 + 18 + 14 + 14, and 10 reserved.
    documents = _render(tmp_path, QUEUE, *both)
    for lane in ("cpu", "gpu-marker", "gpu-docling"):
        env = _env(_pod(documents, f"openrag-indexing-worker-{lane}"))
        assert env["CONCURRENCY_LIMITER_PODS"] == "6"
    assert _env(_pod(documents, "openrag-openrag"))["CONCURRENCY_LIMITER_PODS"] == "2"

    error = _refused(tmp_path, QUEUE, *both, {"indexing": {"postgres": {"maxConnections": 95}}})
    assert "can open 86 Postgres connections" in error
    assert "14 for the gpu-marker lane, 14 for the gpu-docling lane), and 10 are kept for others: 96 in all" in error


def test_a_gpu_lane_beside_the_cpu_lane_needs_shared_volumes(tmp_path):
    error = _refused(tmp_path, QUEUE, _gpu("gpuMarker"), {"persistence": {"accessMode": "ReadWriteOnce"}})
    assert "indexing.workers runs 2 worker pods" in error


def test_the_notes_say_which_gpu_lanes_have_a_worker(tmp_path):
    notes = _notes(tmp_path, QUEUE)
    assert "gpu-marker lane: no worker" in notes
    assert "gpu-docling lane: no worker" in notes

    notes = _notes(tmp_path, QUEUE, _gpu("gpuMarker"), _config(MARKER_MAX_PROCESSES="3"))
    assert "gpu-marker lane: 1 pod(s) of 3 jobs, Deployment openrag-indexing-worker-gpu-marker" in notes
    assert "gpu-marker lane: no worker" not in notes
    assert "gpu-docling lane: no worker" in notes


def test_the_notes_say_what_reaches_a_gpu_lane(tmp_path):
    """A lane PDFLOADER doesn't pick holds a GPU for its presets' PDFs only."""
    presets_only = "PDFLOADER is PyMuPDFLoader, so only the PDFs whose preset picks this lane's parser"
    assert presets_only in _notes(tmp_path, QUEUE, _gpu("gpuMarker"))
    assert "so only the PDFs" not in _notes(tmp_path, QUEUE, _gpu("gpuMarker"), _config(PDFLOADER="MarkerLoader"))

    # A PDFLOADER in a Secret the chart can't read gets past its check.
    unread = {"indexing": {"backend": "queue"}, "env": {"existingSecret": "platform-env"}}
    notes = _notes(tmp_path, unread, _gpu("gpuMarker"))
    assert "PDFLOADER to DoclingLoader" in notes
    assert "PDFLOADER to MarkerLoader" not in notes
    assert "so only the PDFs" not in notes
    assert "can't read, sets" not in _notes(tmp_path, QUEUE)


# --- the shared volumes ------------------------------------------------------------


def test_every_pod_fills_the_venv_under_one_lock(tmp_path):
    """uv refuses to create an environment in a directory that holds a file, so the lock can't be in the venv."""
    documents = _render(tmp_path, QUEUE)
    scripts = set()
    for name in ("openrag-openrag", WORKER):
        [sync] = _pod(documents, name)["initContainers"]
        assert {mount["name"] for mount in sync["volumeMounts"]} == {"venv", "model-weights"}
        scripts.add(sync["args"][-1])

    [script] = scripts
    assert "/app/model_weights/.venv-sync.lock" in script
    assert "/app/.venv/" not in script
    assert script.index("flock 9") < script.index("uv sync")


def test_the_workers_read_uploads_from_the_store_in_use(tmp_path):
    assert "data" in _volumes(_pod(_render(tmp_path, QUEUE), WORKER))

    secret = {"uploadStore": {"s3": {"existingSecret": "bucket-keys"}}}
    pod = _pod(_render(tmp_path, QUEUE, S3, secret), WORKER)
    assert "data" not in _volumes(pod)
    assert {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"} <= set(_env(pod))


def test_bucket_keys_only_the_api_would_get_are_refused(tmp_path):
    keys = {"openrag": {"extraEnv": [{"name": "AWS_ACCESS_KEY_ID", "value": "id"}]}}
    assert "the queue workers don't get" in _refused(tmp_path, QUEUE, S3, keys)


def test_several_workers_need_volumes_every_node_can_mount(tmp_path):
    one_node = {"persistence": {"accessMode": "ReadWriteOnce"}}
    two = _cpu(replicas=2)

    documents = _render(tmp_path, QUEUE, one_node)
    # On another node, a new API pod would wait for the volumes the old one holds.
    assert documents["Deployment", "openrag-openrag"]["spec"]["strategy"]["rollingUpdate"]["maxSurge"] == 0
    assert "data (ReadWriteOnce)" in _refused(tmp_path, QUEUE, one_node, two)

    data_only = {"persistence": {"volumes": {"data": {"accessMode": "ReadWriteOnce"}}}}
    assert "data (ReadWriteOnce)" in _refused(tmp_path, QUEUE, data_only, two)
    # In a bucket, the uploads need no volume.
    _render(tmp_path, QUEUE, data_only, two, S3)
    # The venv and the weights still do.
    assert "venv (ReadWriteOnce)" in _refused(tmp_path, QUEUE, one_node, two, S3)


def test_pods_that_share_a_one_node_volume_run_on_one_node(tmp_path):
    one_node = {"persistence": {"accessMode": "ReadWriteOnce"}}
    preferred = [{"weight": 1, "podAffinityTerm": {"topologyKey": "zone"}}]
    own = {
        "nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{}]}},
        "podAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": preferred},
    }
    documents = _render(tmp_path, QUEUE, one_node, _cpu(affinity=own))
    terms = []
    for name in ("openrag-openrag", WORKER):
        affinity = _pod(documents, name)["affinity"]
        [term] = affinity["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
        assert term["topologyKey"] == "kubernetes.io/hostname"
        terms.append(term)
        # Each pod matches its own term, or the first one could never be scheduled.
        labels = documents["Deployment", name]["spec"]["template"]["metadata"]["labels"]
        [expression] = term["labelSelector"]["matchExpressions"]
        assert expression["operator"] == "In"
        assert labels[expression["key"]] in expression["values"]
        assert term["labelSelector"]["matchLabels"].items() <= labels.items()
    assert terms[0] == terms[1]
    worker = _pod(documents, WORKER)["affinity"]
    assert worker["nodeAffinity"] == own["nodeAffinity"]
    assert worker["podAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"] == preferred

    # Nothing to keep together: every shared volume is ReadWriteMany.
    data_only = {"persistence": {"volumes": {"data": {"accessMode": "ReadWriteOnce"}}}}
    for values in ((), (data_only, S3)):
        documents = _render(tmp_path, QUEUE, *values)
        assert "affinity" not in _pod(documents, "openrag-openrag")
        assert "affinity" not in _pod(documents, WORKER)
    # With Ray, no worker pod shares them.
    assert "affinity" not in _pod(_render(tmp_path, one_node), "openrag-openrag")

    # The first pod could start on a node the other may not use.
    pool = {"nodeSelector": {"pool": "cpu"}}
    for values in ((_cpu(**pool),), ({"openrag": pool},)):
        assert "indexing.workers.cpu.nodeSelector differ" in _refused(tmp_path, QUEUE, one_node, *values)
        _render(tmp_path, QUEUE, *values)
    _render(tmp_path, QUEUE, one_node, _cpu(**pool), {"openrag": pool})

    required = {"podAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [{"topologyKey": "zone"}]}}
    error = _refused(tmp_path, QUEUE, one_node, {"openrag": {"affinity": required}})
    assert "openrag.affinity sets a required podAffinity" in error
    _render(tmp_path, QUEUE, {"openrag": {"affinity": required}})


def test_a_volume_for_one_pod_is_refused_even_for_one_worker(tmp_path):
    error = _refused(tmp_path, QUEUE, {"persistence": {"accessMode": "ReadWriteOncePod"}})
    assert "venv (ReadWriteOncePod)" in error


# --- what the pods share out -------------------------------------------------------


def test_each_deployment_divides_the_budgets_among_its_own_pods(tmp_path):
    values = (
        QUEUE,
        _cpu(replicas=3),
        {"openrag": {"replicas": 2}},
        {"indexing": {"postgres": {"maxConnections": 200}}},
    )
    documents = _render(tmp_path, *values)

    for name, replicas in (("openrag-openrag", 2), (WORKER, 3)):
        assert documents["Deployment", name]["spec"]["replicas"] == replicas
        assert _env(_pod(documents, name))["CONCURRENCY_LIMITER_PODS"] == str(replicas + 1)
        strategy = documents["Deployment", name]["spec"]["strategy"]["rollingUpdate"]
        assert strategy["maxSurge"] + strategy["maxUnavailable"] == 1, "the count allows for one pod more"


def test_the_notes_warn_when_there_are_more_pods_than_permits(tmp_path):
    assert "each still takes 1" not in _notes(tmp_path, QUEUE)

    room = _postgres(maxConnections=200)
    notes = _notes(tmp_path, QUEUE, _cpu(replicas=3), room, _config(LLM_INDEXING_CONCURRENCY="3"))
    assert "LLM_INDEXING_CONCURRENCY is 3 for 4 worker pods" in notes
    assert "VLM_SEMAPHORE is" not in notes
    assert "Indexing\n--------" not in _notes(tmp_path)

    # The API captions images too (extractText), and divides its own count.
    notes = _notes(
        tmp_path, QUEUE, {"openrag": {"replicas": 2}}, _config(VLM_SEMAPHORE="2", POSTGRES_POOL_MAX_SIZE="18")
    )
    assert "VLM_SEMAPHORE is 2 for 3 API pods" in notes
    assert "VLM_SEMAPHORE is 2 for 2 worker pods" not in notes


def test_the_notes_read_what_each_deployment_overrides(tmp_path):
    def extra(name: str) -> list[dict]:
        return [{"name": name, "value": "1"}]

    worker = _notes(tmp_path, QUEUE, _cpu(extraEnv=extra("LLM_INDEXING_CONCURRENCY")))
    assert "LLM_INDEXING_CONCURRENCY is 1 for 2 worker pods" in worker

    api = _notes(tmp_path, QUEUE, {"openrag": {"extraEnv": extra("LLM_SEMAPHORE")}})
    assert "LLM_SEMAPHORE is 1 for 2 API pods" in api
    assert "worker pods during" not in api


def test_the_postgres_connections_must_fit_the_server(tmp_path):
    # 2 x 1 API pods x 20, 2 x replicas workers x (8 + 1 for the heartbeat), 10 reserved.
    _render(tmp_path, QUEUE, _cpu(replicas=2))
    error = _refused(tmp_path, QUEUE, _cpu(replicas=3))
    assert "can open 94 Postgres connections (40 for the API, 54 for the cpu lane)" in error
    assert "10 are kept for others: 104 in all, but indexing.postgres.maxConnections is 100" in error

    _render(tmp_path, QUEUE, _cpu(replicas=3), {"indexing": {"postgres": {"maxConnections": 104}}})
    _render(tmp_path, QUEUE, _cpu(replicas=3), _config(POSTGRES_POOL_MAX_SIZE="18"))
    # What the API reads last is what counts.
    extra = {"openrag": {"extraEnv": [{"name": "POSTGRES_POOL_MAX_SIZE", "value": "50"}]}}
    assert "100 for the API" in _refused(tmp_path, QUEUE, extra)
    source = {"configMapKeyRef": {"name": "pools", "key": "size"}}
    unread = {"openrag": {"extraEnv": [{"name": "POSTGRES_POOL_MAX_SIZE", "valueFrom": source}]}}
    assert "POSTGRES_POOL_MAX_SIZE from a valueFrom" in _refused(tmp_path, QUEUE, unread)
    # Kubernetes reads the valueFrom beside an empty value.
    unread["openrag"]["extraEnv"][0]["value"] = ""
    assert "POSTGRES_POOL_MAX_SIZE from a valueFrom" in _refused(tmp_path, QUEUE, unread)


def test_a_rollout_of_the_api_can_hold_every_old_pool_beside_every_new_one(tmp_path):
    """Kubernetes doesn't count a stopping pod in maxSurge, and it keeps its pool until it exits."""
    two = {"openrag": {"replicas": 2}}
    assert "80 for the API, 18 for the cpu lane" in _refused(tmp_path, QUEUE, two)
    # 4 x 18 + 18 + 10 reserved is the 100 the server accepts.
    _render(tmp_path, QUEUE, two, _config(POSTGRES_POOL_MAX_SIZE="18"))
    refused = _refused(tmp_path, QUEUE, two, _config(POSTGRES_POOL_MAX_SIZE="19"))
    assert "76 for the API" in refused
    # A second rollout before the old pods exit adds theirs: the count doesn't cover it.
    assert "during one rollout" in refused


def test_a_rollout_of_a_lane_can_hold_every_old_pool_beside_every_new_one(tmp_path):
    """The next worker is stopped once the new one is ready, before the last one has exited."""
    two = _gpu("gpuMarker", replicas=2)
    spec = _render(tmp_path, QUEUE, two)["Deployment", "openrag-indexing-worker-gpu-marker"]["spec"]
    assert spec["minReadySeconds"] < spec["template"]["spec"]["terminationGracePeriodSeconds"]
    # Two old and two new pods, each with a pool of 6 and its heartbeat's connection.
    refused = _refused(tmp_path, QUEUE, two, _postgres(maxConnections=95))
    assert "40 for the API, 18 for the cpu lane, 28 for the gpu-marker lane" in refused


def test_a_blank_pool_in_the_secret_hides_the_one_in_the_config(tmp_path):
    """As in the pod, where the Secret wins over the ConfigMap; the guide says to remove it."""
    values = ({"openrag": {"replicas": 2}}, _config(POSTGRES_POOL_MAX_SIZE="18"))
    _render(tmp_path, QUEUE, *values)
    blank = {"env": {"secrets": {"POSTGRES_POOL_MAX_SIZE": ""}}}
    assert "80 for the API" in _refused(tmp_path, QUEUE, *values, blank)


def test_the_apis_smallest_pool_must_fit_its_largest(tmp_path):
    """asyncpg refuses a min_size above max_size, so the API would not start."""

    def pool(*values: dict) -> tuple[str, str]:
        [container] = _pod(_render(tmp_path, QUEUE, *values), "openrag-openrag")["containers"]
        names = [entry["name"] for entry in container["env"]]
        assert names.count("POSTGRES_POOL_MIN_SIZE") == names.count("POSTGRES_POOL_MAX_SIZE") == 1
        env = {entry["name"]: entry.get("value") for entry in container["env"]}
        return env["POSTGRES_POOL_MIN_SIZE"], env["POSTGRES_POOL_MAX_SIZE"]

    def extra(value: str) -> dict:
        return {"openrag": {"extraEnv": [{"name": "POSTGRES_POOL_MIN_SIZE", "value": value}]}}

    four = _config(POSTGRES_POOL_MAX_SIZE="4")
    # Five API replicas and both GPU lanes fit the server with a pool of 4.
    wide = ({"openrag": {"replicas": 5}}, _gpu("gpuMarker"), _gpu("gpuDocling"))
    assert "POSTGRES_POOL_MIN_SIZE is 5 for the API" in _refused(tmp_path, QUEUE, *wide, four)
    assert pool(*wide, four, _config(POSTGRES_POOL_MIN_SIZE="2")) == ("2", "4")
    # The two may be equal, and the app's own defaults are 5 and 20.
    assert pool(_config(POSTGRES_POOL_MAX_SIZE="5")) == ("5", "5")
    assert pool() == (str(RDBConfig(password="x").pool_min_size), "20")

    # Read where the pod reads it, a blank value being the default.
    assert pool(four, {"env": {"secrets": {"POSTGRES_POOL_MIN_SIZE": "3"}}}) == ("3", "4")
    assert pool(four, extra("1")) == ("1", "4")
    assert pool(extra(" ")) == ("5", "20")
    assert "POSTGRES_POOL_MIN_SIZE is 5" in _refused(tmp_path, QUEUE, four, extra(" "))
    # A Secret the chart can't read could hold a larger one: the container's env wins over it.
    unread = _render(tmp_path, {"indexing": {"backend": "queue"}, "env": {"existingSecret": "platform-env"}})
    assert _env(_pod(unread, "openrag-openrag"))["POSTGRES_POOL_MIN_SIZE"] == "5"
    source = {"secretKeyRef": {"name": "pools", "key": "min"}}
    by_reference = {"openrag": {"extraEnv": [{"name": "POSTGRES_POOL_MIN_SIZE", "valueFrom": source}]}}
    assert "POSTGRES_POOL_MIN_SIZE from a valueFrom" in _refused(tmp_path, QUEUE, by_reference)
    # With Ray the chart leaves both to the app.
    [container] = _pod(_render(tmp_path, RAY), "openrag-openrag")["containers"]
    assert "POSTGRES_POOL_MIN_SIZE" not in [entry["name"] for entry in container.get("env", [])]


def test_the_api_gets_the_pool_the_chart_counted(tmp_path):
    def pools(*values: dict) -> list[str]:
        [container] = _pod(_render(tmp_path, *values), "openrag-openrag")["containers"]
        return [entry["value"] for entry in container.get("env", []) if entry["name"] == "POSTGRES_POOL_MAX_SIZE"]

    # The Secret could hold another value: a container's env wins over it.
    unread = {"indexing": {"backend": "queue"}, "env": {"existingSecret": "platform-env"}}
    assert pools(unread) == ["20"]
    assert pools(unread, _config(POSTGRES_POOL_MAX_SIZE="12")) == ["12"]
    assert pools(QUEUE, {"env": {"secrets": {"POSTGRES_POOL_MAX_SIZE": "14"}}}) == ["14"]
    own = {"openrag": {"extraEnv": [{"name": "POSTGRES_POOL_MAX_SIZE", "value": "15"}]}}
    assert pools(QUEUE, own) == ["15"]
    # The app stops on a blank number: the pod gets the default that was counted.
    blank = [{"name": "POSTGRES_POOL_MAX_SIZE", "value": " "}, {"name": "LOG_LEVEL", "value": "DEBUG"}]
    assert pools(QUEUE, {"openrag": {"extraEnv": blank}}) == ["20"]
    documents = _render(tmp_path, QUEUE, {"openrag": {"extraEnv": blank}})
    assert _env(_pod(documents, "openrag-openrag"))["LOG_LEVEL"] == "DEBUG"
    assert pools(RAY, own) == ["15"]
    assert pools(RAY) == []


# --- refused settings --------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "named"),
    [
        ({"ray": {"enabled": True}}, "ray.enabled is set"),
        ({"ray": {"externalCluster": True}}, "ray.externalCluster is set"),
        ({"ray": {"metrics": {"podMonitor": {"enabled": True}}}}, "ray.metrics.podMonitor.enabled is set"),
        ({"openrag": {"rayDashboard": {"ingress": {"enabled": True}}}}, "openrag.rayDashboard.ingress.enabled is set"),
        (_config(RAY_ADDRESS="ray://head:10001"), "RAY_ADDRESS is set"),
        ({"env": {"secrets": {"RAY_ADDRESS": "ray://head:10001"}}}, "RAY_ADDRESS is set"),
        (_config(FILE_FENCES="ray"), "FILE_FENCES is"),
        (_config(AUDIOLOADER="LocalWhisperLoader"), "AUDIOLOADER is LocalWhisperLoader"),
        (_config(INDEXING_BACKEND="ray"), "INDEXING_BACKEND is"),
        (_config(CONCURRENCY_LIMITER_PODS="4"), "env.config sets CONCURRENCY_LIMITER_PODS"),
        ({"env": {"secrets": {"INDEXING_SECRETS_KEY": " "}}}, "env.secrets.INDEXING_SECRETS_KEY must be set"),
        ({"openrag": {"extraEnv": [{"name": "FILE_FENCES", "value": "ray"}]}}, "openrag.extraEnv sets FILE_FENCES"),
        (
            {"openrag": {"extraEnv": [{"name": "INDEXING_SECRETS_KEY", "value": "k"}]}},
            "openrag.extraEnv sets INDEXING_SECRETS_KEY",
        ),
        (_cpu(extraEnv=[{"name": "UPLOAD_STORE", "value": "s3"}]), "indexing.workers.cpu.extraEnv sets UPLOAD_STORE"),
        (
            _cpu(extraEnv=[{"name": "AUDIOLOADER", "value": "LocalWhisperLoader"}]),
            "indexing.workers.cpu.extraEnv sets AUDIOLOADER",
        ),
        (
            _cpu(extraEnv=[{"name": "INDEXING_SECRETS_KEY", "value": "k"}]),
            "indexing.workers.cpu.extraEnv sets INDEXING_SECRETS_KEY",
        ),
        # The app skips a blank value for its own default, which is Ray's.
        ({"env": {"secrets": {"INDEXING_BACKEND": ""}}}, "env.secrets.INDEXING_BACKEND is blank"),
        ({"env": {"secrets": {"FILE_FENCES": " "}}}, "env.secrets.FILE_FENCES is blank"),
        (_config(AUDIOLOADER=""), "env.config.AUDIOLOADER is blank"),
        (
            {"openrag": {"extraEnv": [{"name": "PDFLOADER", "value": "MarkerLoader"}]}},
            "openrag.extraEnv sets PDFLOADER",
        ),
        (
            _gpu("gpuMarker", extraEnv=[{"name": "PDFLOADER", "value": "MarkerLoader"}]),
            "indexing.workers.gpuMarker.extraEnv sets PDFLOADER",
        ),
        (_cpu(replicas=0), "indexing.workers.cpu.replicas is 0"),
        (_gpu("gpuMarker", replicas=-1), "indexing.workers.gpuMarker.replicas is -1"),
        # Read as 0, it would leave the lane without a worker.
        (_gpu("gpuMarker", replicas="one"), 'indexing.workers.gpuMarker.replicas is "one"; set a whole number'),
        ([_gpu("gpuMarker"), _config(MARKER_MAX_PROCESSES="2.5")], 'MARKER_MAX_PROCESSES is "2.5"; set a whole'),
        (_gpu("gpuMarker", concurrency=2), "indexing.workers.gpuMarker.concurrency is set"),
        (_cpu(concurrency=0), "indexing.workers.cpu.concurrency is 0"),
        (_cpu(concurrency=8), "indexing.workers.cpu.postgresPoolMaxSize is 8 for 8 jobs"),
        ({"indexing": {"workers": {"shutdownGraceSeconds": -1}}}, "shutdownGraceSeconds is -1"),
        # Each would render as 0.
        ({"indexing": {"workers": {"shutdownGraceSeconds": "25s"}}}, 'shutdownGraceSeconds is "25s"; set a whole'),
        ({"indexing": {"workers": {"shutdownGraceSeconds": 2.5}}}, 'shutdownGraceSeconds is "2.5"; set a whole'),
        (_config(POSTGRES_POOL_MAX_SIZE="many"), 'POSTGRES_POOL_MAX_SIZE is "many"; set a whole number'),
        (_cpu(concurrency="four"), 'indexing.workers.cpu.concurrency is "four"; set a whole number'),
        (_cpu(replicas="two"), 'indexing.workers.cpu.replicas is "two"; set a whole number'),
        (_cpu(postgresPoolMaxSize="8x"), 'indexing.workers.cpu.postgresPoolMaxSize is "8x"; set a whole number'),
        ({"openrag": {"replicas": "two"}}, 'openrag.replicas is "two"; set a whole number'),
        (_postgres(maxConnections="1k"), 'maxConnections is "1k"; set a whole number'),
        (_postgres(reservedConnections="ten"), 'reservedConnections is "ten"; set a whole number'),
        # Each would loosen the connection check.
        (_postgres(reservedConnections=-50), "reservedConnections is -50; set 0 or more"),
        (_config(POSTGRES_POOL_MAX_SIZE="-20"), "POSTGRES_POOL_MAX_SIZE is -20; set 1 or more"),
        (_config(POSTGRES_POOL_MIN_SIZE="-1"), "POSTGRES_POOL_MIN_SIZE is -1; set 0 or more"),
        (_config(POSTGRES_POOL_MIN_SIZE="few"), 'POSTGRES_POOL_MIN_SIZE is "few"; set a whole number'),
        ({"openrag": {"replicas": -1}}, "openrag.replicas is -1; set 0 or more"),
    ],
)
def test_the_queue_refuses(tmp_path, values, named):
    assert named in _refused(tmp_path, QUEUE, *(values if isinstance(values, list) else [values]))


@pytest.mark.parametrize("name", ["POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DATABASE", "VDB_COLLECTION_NAME"])
def test_the_api_and_the_workers_use_one_database(tmp_path, name):
    """On another database, a worker never sees the jobs the API queues."""
    entry = {"extraEnv": [{"name": name, "value": "other"}]}
    assert f"openrag.extraEnv sets {name}" in _refused(tmp_path, QUEUE, {"openrag": entry})
    assert f"indexing.workers.cpu.extraEnv sets {name}" in _refused(tmp_path, QUEUE, _cpu(**entry))
    # Ray's indexing runs in the API's own pod: nothing to keep in step.
    _render(tmp_path, RAY, {"openrag": entry})
    pod = _pod(_render(tmp_path, QUEUE, _config(**{name: "other"})), WORKER)
    assert {"configMapRef": {"name": "openrag-env"}} in pod["containers"][0]["envFrom"]


@pytest.mark.parametrize("source", ["config", "secrets"])
@pytest.mark.parametrize("value", ["true", "True", "1", "yes", "ON"])
def test_ray_serve_is_refused_with_the_queue(tmp_path, source, value):
    error = _refused(tmp_path, QUEUE, {"env": {source: {"ENABLE_RAY_SERVE": value}}})
    assert "ENABLE_RAY_SERVE is set with indexing.backend queue" in error


def test_the_downgrade_guide_stops_the_workers_of_every_lane(tmp_path):
    guide = (ROOT / "docs/content/docs/documentation/upgrading.md").read_text(encoding="utf-8")
    [names] = re.findall(
        r'WORKERS="app\.kubernetes\.io/instance=\$FULLNAME,app\.kubernetes\.io/name in \((.+)\)"', guide
    )
    documents = _render(tmp_path, QUEUE, _gpu("gpuMarker"), _gpu("gpuDocling"))
    workers = [document for (kind, name), document in documents.items() if kind == "Deployment" and "worker" in name]
    labels = [deployment["metadata"]["labels"] for deployment in workers]
    assert sorted(label["app.kubernetes.io/name"] for label in labels) == sorted(names.split(","))
    assert {label["app.kubernetes.io/instance"] for label in labels} == {"openrag"}
    # `kubectl wait` selects the pods with the same two labels.
    for deployment in workers:
        pod = deployment["spec"]["template"]["metadata"]["labels"]
        for key in ("app.kubernetes.io/name", "app.kubernetes.io/instance"):
            assert pod[key] == deployment["metadata"]["labels"][key]


def test_the_target_down_runbook_finds_every_lanes_pods(tmp_path):
    runbook = (ROOT / "docs/deployment/runbooks/OpenRagTargetDown.md").read_text(encoding="utf-8")
    assert "app.kubernetes.io/name=indexing-worker-<lane>,app.kubernetes.io/instance=openrag" in runbook
    documents = _render(tmp_path, QUEUE, _gpu("gpuMarker"), _gpu("gpuDocling"))
    for lane in ("cpu", "gpu-marker", "gpu-docling"):
        labels = documents["Deployment", f"openrag-indexing-worker-{lane}"]["spec"]["template"]["metadata"]["labels"]
        assert labels["app.kubernetes.io/name"] == f"indexing-worker-{lane}"
        assert labels["app.kubernetes.io/instance"] == "openrag"
        assert lane in runbook


def test_rays_settings_stay_out_of_the_queues_secret(tmp_path):
    secrets = {"env": {"secrets": {"RAY_POOL_SIZE": "2", "ENABLE_RAY_SERVE": "false", "API_KEY": "key"}}}

    def keys(*values: dict) -> set[str]:
        secret = _render(tmp_path, *values, secrets)["Secret", "openrag-env-secrets"]
        return set(secret.get("stringData") or secret["data"])

    assert "API_KEY" in keys(QUEUE)
    assert not {"RAY_POOL_SIZE", "ENABLE_RAY_SERVE"} & keys(QUEUE)
    assert {"RAY_POOL_SIZE", "ENABLE_RAY_SERVE", "API_KEY"} <= keys(RAY)


def test_a_backend_set_only_in_the_env_is_refused(tmp_path):
    """The API would run on the queue with no worker deployed."""
    assert "set indexing.backend" in _refused(tmp_path, _config(INDEXING_BACKEND="queue"))
    assert 'indexing.backend is "kafka"' in _refused(tmp_path, {"indexing": {"backend": "kafka"}})


def test_an_existing_secret_is_trusted_to_hold_the_key(tmp_path):
    documents = _render(tmp_path, {"indexing": {"backend": "queue"}, "env": {"existingSecret": "platform-env"}})
    [_, secret] = _pod(documents, WORKER)["containers"][0]["envFrom"]
    assert secret == {"secretRef": {"name": "platform-env"}}
    # It could also hold Ray's settings, which the chart can't see: env wins over envFrom.
    for name in ("openrag-openrag", WORKER):
        env = _env(_pod(documents, name))
        assert (env["INDEXING_BACKEND"], env["FILE_FENCES"]) == ("queue", "postgres")


def test_only_the_init_container_syncs_the_shared_venv(tmp_path):
    """The API's entrypoint runs `uv run`, which would sync again, outside the lock."""
    documents = _render(tmp_path, QUEUE)
    for name in ("openrag-openrag", WORKER):
        pod = _pod(documents, name)
        assert _env(pod)["UV_NO_SYNC"] == "1"
        assert "UV_NO_SYNC" not in str(pod["initContainers"])
    assert "UV_NO_SYNC" not in _env(_pod(_render(tmp_path), "openrag-openrag"))
