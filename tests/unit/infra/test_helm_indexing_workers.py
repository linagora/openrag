"""The chart's queue backend (#1589): a worker Deployment per lane, and nothing of Ray's.

``indexing.backend`` decides what the chart deploys. With ``queue`` the API and
the workers read one ConfigMap, share the volumes and divide the model budgets
and the Postgres connections, so most of what can go wrong shows only at run
time, on a cluster: the chart refuses it at render instead.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from pathlib import Path
from textwrap import indent

import pytest
import yaml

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
S3 = {"uploadStore": {"type": "s3", "s3": {"bucket": "uploads"}}}
WORKER = "openrag-indexing-worker-cpu"


def _merge(base: dict, extra: dict) -> dict:
    merged = dict(base)
    for key, value in extra.items():
        merged[key] = _merge(merged[key], value) if isinstance(value, dict) and key in merged else value
    return merged


def _cpu(**settings) -> dict:
    return {"indexing": {"workers": {"cpu": settings}}}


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

    documents = _render(tmp_path, QUEUE, {"indexing": {"workers": {"shutdownGraceSeconds": grace}}})
    assert _pod(documents, WORKER)["terminationGracePeriodSeconds"] >= grace + after_grace
    spec = documents["Deployment", WORKER]["spec"]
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
    assert WORKER not in targets(vault)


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

    notes = _notes(tmp_path, QUEUE, _cpu(replicas=3), _config(LLM_INDEXING_CONCURRENCY="3"))
    assert "LLM_INDEXING_CONCURRENCY is 3 for 4 worker pods" in notes
    assert "VLM_SEMAPHORE is" not in notes
    assert "Indexing\n--------" not in _notes(tmp_path)

    # The API captions images too (extractText), and divides its own count.
    notes = _notes(tmp_path, QUEUE, {"openrag": {"replicas": 2}}, _config(VLM_SEMAPHORE="2"))
    assert "VLM_SEMAPHORE is 2 for 3 API pods" in notes
    assert "VLM_SEMAPHORE is 2 for 2 worker pods" not in notes


def test_the_notes_warn_when_the_api_still_asks_for_a_gpu(tmp_path):
    warning = "The API asks for a GPU"
    no_gpu = {"nvidia.com/gpu": None}
    assert warning in _notes(tmp_path, QUEUE)
    assert warning in _notes(tmp_path, QUEUE, {"openrag": {"resources": {"requests": no_gpu}}})
    assert warning not in _notes(tmp_path, QUEUE, {"openrag": {"resources": {"requests": no_gpu, "limits": no_gpu}}})
    assert warning not in _notes(tmp_path)


def test_the_notes_read_what_each_deployment_overrides(tmp_path):
    def extra(name: str) -> list[dict]:
        return [{"name": name, "value": "1"}]

    worker = _notes(tmp_path, QUEUE, _cpu(extraEnv=extra("LLM_INDEXING_CONCURRENCY")))
    assert "LLM_INDEXING_CONCURRENCY is 1 for 2 worker pods" in worker

    api = _notes(tmp_path, QUEUE, {"openrag": {"extraEnv": extra("LLM_SEMAPHORE")}})
    assert "LLM_SEMAPHORE is 1 for 2 API pods" in api
    assert "worker pods during" not in api


def test_the_postgres_connections_must_fit_the_server(tmp_path):
    # (1 + 1) API pods x 20, (replicas + 1) workers x (8 + 1 for the heartbeat), 10 reserved.
    _render(tmp_path, QUEUE, _cpu(replicas=4))
    error = _refused(tmp_path, QUEUE, _cpu(replicas=5))
    assert "can open 104 Postgres connections (40 for the API, 54 for the cpu lane, 10 kept for others)" in error

    _render(tmp_path, QUEUE, _cpu(replicas=5), {"indexing": {"postgres": {"maxConnections": 104}}})
    _render(tmp_path, QUEUE, _cpu(replicas=5), _config(POSTGRES_POOL_MAX_SIZE="18"))
    # What the API reads last is what counts.
    extra = {"openrag": {"extraEnv": [{"name": "POSTGRES_POOL_MAX_SIZE", "value": "50"}]}}
    assert "100 for the API" in _refused(tmp_path, QUEUE, extra)
    source = {"configMapKeyRef": {"name": "pools", "key": "size"}}
    unread = {"openrag": {"extraEnv": [{"name": "POSTGRES_POOL_MAX_SIZE", "valueFrom": source}]}}
    assert "POSTGRES_POOL_MAX_SIZE from a valueFrom" in _refused(tmp_path, QUEUE, unread)
    # Kubernetes reads the valueFrom beside an empty value.
    unread["openrag"]["extraEnv"][0]["value"] = ""
    assert "POSTGRES_POOL_MAX_SIZE from a valueFrom" in _refused(tmp_path, QUEUE, unread)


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
    assert pools() == []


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
        (_cpu(replicas=0), "indexing.workers.cpu.replicas is 0"),
        (_cpu(concurrency=0), "indexing.workers.cpu.concurrency is 0"),
        (_cpu(concurrency=8), "indexing.workers.cpu.postgresPoolMaxSize is 8 for 8 jobs"),
        ({"indexing": {"workers": {"shutdownGraceSeconds": -1}}}, "shutdownGraceSeconds is -1"),
        # Each would render as 0.
        ({"indexing": {"workers": {"shutdownGraceSeconds": "25s"}}}, 'shutdownGraceSeconds is "25s"; set a whole'),
        ({"indexing": {"workers": {"shutdownGraceSeconds": 2.5}}}, 'shutdownGraceSeconds is "2.5"; set a whole'),
        (_config(POSTGRES_POOL_MAX_SIZE="many"), 'POSTGRES_POOL_MAX_SIZE is "many"; set a whole number'),
        (_cpu(concurrency="four"), 'indexing.workers.cpu.concurrency is "four"; set a whole number'),
    ],
)
def test_the_queue_refuses(tmp_path, values, named):
    assert named in _refused(tmp_path, QUEUE, values)


@pytest.mark.parametrize("name", ["POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DATABASE", "VDB_COLLECTION_NAME"])
def test_the_api_and_the_workers_use_one_database(tmp_path, name):
    """On another database, a worker never sees the jobs the API queues."""
    entry = {"extraEnv": [{"name": name, "value": "other"}]}
    assert f"openrag.extraEnv sets {name}" in _refused(tmp_path, QUEUE, {"openrag": entry})
    assert f"indexing.workers.cpu.extraEnv sets {name}" in _refused(tmp_path, QUEUE, _cpu(**entry))
    # Ray's indexing runs in the API's own pod: nothing to keep in step.
    _render(tmp_path, {"openrag": entry})
    pod = _pod(_render(tmp_path, QUEUE, _config(**{name: "other"})), WORKER)
    assert {"configMapRef": {"name": "openrag-env"}} in pod["containers"][0]["envFrom"]


@pytest.mark.parametrize("source", ["config", "secrets"])
def test_ray_serve_is_refused_with_the_queue(tmp_path, source):
    error = _refused(tmp_path, QUEUE, {"env": {source: {"ENABLE_RAY_SERVE": "true"}}})
    assert "ENABLE_RAY_SERVE is set with indexing.backend queue" in error


def test_rays_settings_stay_out_of_the_queues_secret(tmp_path):
    secrets = {"env": {"secrets": {"RAY_POOL_SIZE": "2", "ENABLE_RAY_SERVE": "false", "API_KEY": "key"}}}

    def keys(*values: dict) -> set[str]:
        secret = _render(tmp_path, *values, secrets)["Secret", "openrag-env-secrets"]
        return set(secret.get("stringData") or secret["data"])

    assert "API_KEY" in keys(QUEUE)
    assert not {"RAY_POOL_SIZE", "ENABLE_RAY_SERVE"} & keys(QUEUE)
    assert {"RAY_POOL_SIZE", "ENABLE_RAY_SERVE", "API_KEY"} <= keys()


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
