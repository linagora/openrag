"""Guards on the chart's scrape wiring for Ray, Postgres and Milvus.

Every failure mode here is silent: a monitor pointed at a port name nothing
declares, or a Ray node back on KubeRay's default port, still renders and
installs. The static checks read the chart as text and run anywhere. Reading
text cannot tell whether a selector matches any pod, so the rendered checks
below run the chart through Helm, with the Postgres and Milvus sub-charts where
their pods are what a policy must match.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path
from textwrap import indent

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
CHART_DIR = ROOT / "infra" / "charts" / "openrag-stack"
TEMPLATES = CHART_DIR / "templates"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")
requires_helm = pytest.mark.skipif(HELM is None, reason="Helm is not installed")


def _values() -> dict:
    return yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))


def _template(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


def _ray_metrics_port() -> int:
    helpers = _template("_helpers.tpl")
    match = re.search(r'define "openrag-stack\.rayMetricsPort" -}}\s*(\d+)', helpers)
    assert match, "openrag-stack.rayMetricsPort no longer defines a literal port"
    return int(match.group(1))


def test_ray_metrics_port_is_not_a_public_port() -> None:
    """The externalPorts rule matches by port number on every pod in the namespace."""
    assert _ray_metrics_port() not in _values()["networkPolicy"]["externalPorts"]


@pytest.mark.parametrize("role", ["primary", "readReplicas"])
def test_postgres_subchart_policy_does_not_open_the_exporter_to_every_source(role: str) -> None:
    """bitnami's own policy, with its allowExternal default, admits any source on 5432 and 9187.
    The read replicas carry a second copy, rendered with architecture: replication."""
    policy = _values()["postgresql"][role]["networkPolicy"]
    assert policy.get("enabled") is False or policy.get("allowExternal") is False


def test_workers_override_kuberays_default_metrics_port() -> None:
    """Workers run $KUBERAY_GEN_RAY_START_CMD, which defaults to --metrics-export-port=8080."""
    raycluster = _template("raycluster.yaml")
    workers = raycluster[raycluster.index("workerGroupSpecs:") :]
    assert 'metrics-export-port: "{{ include "openrag-stack.rayMetricsPort" $ }}"' in workers
    assert '"--metrics-export-port={{ include "openrag-stack.rayMetricsPort" . }}"' in raycluster


def test_head_and_workers_declare_the_port_name_kuberay_and_the_podmonitor_use() -> None:
    """KubeRay appends its own `metrics: 8080` to any Ray container without a port of that name."""
    raycluster = _template("raycluster.yaml")
    declared = re.findall(
        r'- containerPort: \{\{ include "openrag-stack\.rayMetricsPort" [.$] \}\}\s+name: (\S+)',
        raycluster,
    )
    assert declared == ["metrics", "metrics"], f"head and worker metrics ports: {declared}"
    assert '- port: {{ ternary "metrics" "ray-metrics" .Values.ray.enabled }}' in _template("datastore-metrics.yaml")


def _pod_monitor_metric_relabelings() -> list[dict]:
    template = _template("datastore-metrics.yaml")
    start = template.index("      metricRelabelings:")
    block = template[start : template.index("{{- end }}", start)]
    return yaml.safe_load(textwrap.dedent(block))["metricRelabelings"]


def test_pod_monitor_stores_openrag_series_under_their_unprefixed_names() -> None:
    """Ray prefixes ray.util.metrics names with ray_; the alert rules query the bare names."""
    rules = _pod_monitor_metric_relabelings()
    # WorkerId keeps concurrent workers' series apart: without it one scrape
    # carries duplicate samples and Prometheus rejects all of it.
    assert not [r for r in rules if r.get("action") in ("labeldrop", "labelkeep")]

    def relabel(name: str) -> str:
        for rule in rules:
            if rule.get("action", "replace") != "replace" or rule.get("targetLabel") != "__name__":
                continue
            assert rule["sourceLabels"] == ["__name__"]
            # Prometheus anchors the regex and writes $1 for a group reference.
            match = re.fullmatch(rule["regex"], name)
            if match:
                name = match.expand(rule["replacement"].replace("$", "\\"))
        return name

    assert relabel("ray_openrag_ingest_documents_total") == "openrag_ingest_documents_total"
    assert relabel("ray_openrag_ingest_stage_duration_seconds_bucket") == (
        "openrag_ingest_stage_duration_seconds_bucket"
    )
    # Ray's own metrics keep the names its bundled dashboards query.
    assert relabel("ray_node_cpu_utilization") == "ray_node_cpu_utilization"


def test_scrape_wiring_is_off_by_default() -> None:
    """The monitors need the Operator's CRDs, and the Postgres exporter restarts Postgres."""
    values = _values()
    assert values["networkPolicy"]["metricsFrom"] == []
    assert values["ray"]["metrics"]["podMonitor"]["enabled"] is False
    assert values["postgresql"]["metrics"]["enabled"] is False
    assert values["postgresql"]["metrics"]["serviceMonitor"]["enabled"] is False
    assert values["milvus"]["metrics"]["serviceMonitor"]["enabled"] is False


def test_monitor_label_keys_match_what_each_chart_reads() -> None:
    """A mistyped key is ignored, and the unlabelled monitor is never selected."""
    values = _values()
    assert "labels" in values["ray"]["metrics"]["podMonitor"]
    assert "labels" in values["postgresql"]["metrics"]["serviceMonitor"]
    assert "additionalLabels" in values["milvus"]["metrics"]["serviceMonitor"]
    assert ".Values.ray.metrics.podMonitor.labels" in _template("datastore-metrics.yaml")


# Rendered checks. The chart is copied without the sub-charts it does not need:
# they are fetched archives (`helm dependency build`), not in the repository.
REQUIRED_SECRETS = [
    "--set",
    "env.secrets.AUTH_TOKEN=or-unit-test-token-0123",
    "--set",
    "postgresql.auth.password=unit-test-password-0123",
    "--set",
    "minioCredentials.accessKey=unit-test-minio",
    "--set",
    "minioCredentials.secretKey=unit-test-minio-secret-0123",
]
POSTGRES_SUPERUSER = ["--set", "postgresql.auth.postgresPassword=unit-test-superuser-0123"]
METRICS_FROM = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}}}]
#: This release's RayCluster, with the API pointed at it: the chart refuses
#: ray.enabled=true without a RAY_ADDRESS, Ray Serve or not.
RAY_CLUSTER = ["--set", "ray.enabled=true", "--set", "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001"]
RAY_MONITOR = [*RAY_CLUSTER, "--set", "ray.metrics.podMonitor.enabled=true"]
POSTGRES_MONITOR = [
    "--set",
    "postgresql.metrics.enabled=true",
    *POSTGRES_SUPERUSER,
    "--set",
    "postgresql.metrics.serviceMonitor.enabled=true",
]
MILVUS_MONITOR = ["--set", "milvus.metrics.serviceMonitor.enabled=true"]
EVERY_MONITOR = [*RAY_MONITOR, *POSTGRES_MONITOR, *MILVUS_MONITOR]
EVERY_EXPORTER = [*EVERY_MONITOR, "--set-json", f"networkPolicy.metricsFrom={json.dumps(METRICS_FROM)}"]
DATASTORES = ("postgresql", "milvus")


def _archive(name: str) -> Path | None:
    return next(iter(sorted((CHART_DIR / "charts").glob(f"{name}-[0-9]*.tgz"))), None)


requires_datastore_charts = pytest.mark.skipif(
    HELM is None or not all(_archive(name) for name in DATASTORES),
    reason="needs Helm and the postgresql and milvus archives (helm dependency build)",
)


def _chart(tmp_path: Path, *subcharts: str) -> Path:
    chart = tmp_path / "openrag-stack"
    shutil.copytree(TEMPLATES, chart / "templates")
    shutil.copytree(CHART_DIR / "dashboards", chart / "dashboards")
    # monitoring.bundled also renders the alert rules, read from rules/.
    shutil.copytree(CHART_DIR / "rules", chart / "rules")
    shutil.copy(CHART_DIR / "values.yaml", chart / "values.yaml")
    meta = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    meta["dependencies"] = [d for d in meta["dependencies"] if d["name"] in subcharts]
    (chart / "Chart.yaml").write_text(yaml.safe_dump(meta), encoding="utf-8")
    (chart / "charts").mkdir()
    for name in subcharts:
        shutil.copy(_archive(name), chart / "charts")
    return chart


def _render(chart: Path, *args: str) -> subprocess.CompletedProcess[str]:
    assert HELM is not None
    return subprocess.run(
        [HELM, "template", "openrag", str(chart), "--namespace", "rag", *REQUIRED_SECRETS, *args],
        check=False,
        capture_output=True,
        text=True,
    )


def _objects(chart: Path, *args: str) -> list[dict]:
    result = _render(chart, *args)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _pods(objects: list[dict]) -> list[tuple[str, dict, list[dict]]]:
    """(name, labels, containers) for every pod the objects ask for. KubeRay
    creates the Ray pods itself and labels them with their cluster and node type,
    so those labels are added here as KubeRay would."""
    pods = []
    for obj in objects:
        name = f"{obj['kind']}/{obj['metadata']['name']}"
        if obj["kind"] in ("Deployment", "StatefulSet", "DaemonSet"):
            template = obj["spec"]["template"]
            pods.append((name, template["metadata"].get("labels") or {}, template["spec"]["containers"]))
        elif obj["kind"] == "RayCluster":
            groups = [("head", obj["spec"]["headGroupSpec"])]
            groups += [("worker", group) for group in obj["spec"].get("workerGroupSpecs", [])]
            for node_type, group in groups:
                template = group["template"]
                labels = {
                    **((template.get("metadata") or {}).get("labels") or {}),
                    "ray.io/cluster": obj["metadata"]["name"],
                    "ray.io/node-type": node_type,
                    "ray.io/is-ray-node": "yes",
                }
                pods.append((f"{name}/{node_type}", labels, template["spec"]["containers"]))
    return pods


def _selected(pods: list[tuple[str, dict, list[dict]]], match_labels: dict) -> list[tuple[str, dict, list[dict]]]:
    return [pod for pod in pods if match_labels.items() <= pod[1].items()]


def _container_ports(containers: list[dict]) -> list[dict]:
    return [port for container in containers for port in container.get("ports", [])]


@requires_datastore_charts
def test_each_metrics_policy_opens_a_port_every_pod_it_selects_exports(tmp_path: Path) -> None:
    """A misspelled selector opens nothing and a wrong port opens a dead one:
    both render, and both leave the targets down behind the default-deny."""
    objects = _objects(_chart(tmp_path, *DATASTORES), *EVERY_EXPORTER)
    pods = _pods(objects)
    policies = [p for p in objects if p["kind"] == "NetworkPolicy" and p["metadata"]["name"].endswith("-metrics")]

    assert sorted(p["metadata"]["name"] for p in policies) == [
        "openrag-milvus-metrics",
        "openrag-postgresql-metrics",
        "openrag-raycluster-metrics",
    ]
    for policy in policies:
        name = policy["metadata"]["name"]
        (rule,) = policy["spec"]["ingress"]
        assert rule["from"] == METRICS_FROM
        (port,) = [entry["port"] for entry in rule["ports"]]
        selected = _selected(pods, policy["spec"]["podSelector"]["matchLabels"])
        assert selected, f"{name} selects no pod"
        for pod_name, _, containers in selected:
            assert port in [p["containerPort"] for p in _container_ports(containers)], (
                f"{name} opens {port}, which {pod_name} does not export"
            )


@requires_helm
def test_the_ray_pod_monitor_scrapes_head_and_workers_where_they_export(tmp_path: Path) -> None:
    """The port the PodMonitor names must be the one each node's ray start listens on."""
    objects = _objects(_chart(tmp_path), *RAY_MONITOR)
    (monitor,) = [obj for obj in objects if obj["kind"] == "PodMonitor"]
    (cluster,) = [obj for obj in objects if obj["kind"] == "RayCluster"]
    (endpoint,) = monitor["spec"]["podMetricsEndpoints"]

    head_args = cluster["spec"]["headGroupSpec"]["template"]["spec"]["containers"][0]["args"]
    exported = {"head": int(next(a for a in head_args if "--metrics-export-port" in a).rsplit("=", 1)[1])}
    for group in cluster["spec"]["workerGroupSpecs"]:
        exported["worker"] = int(group["rayStartParams"]["metrics-export-port"])

    selected = _selected(_pods(objects), monitor["spec"]["selector"]["matchLabels"])
    assert sorted(labels["ray.io/node-type"] for _, labels, _ in selected) == ["head", "worker"]
    for pod_name, labels, containers in selected:
        named = [p["containerPort"] for p in _container_ports(containers) if p.get("name") == endpoint["port"]]
        assert named == [exported[labels["ray.io/node-type"]]], pod_name


EMBEDDED_RAY_MONITOR = ["--set", "ray.metrics.podMonitor.enabled=true"]


def _openrag_container(objects: list[dict]) -> dict:
    (deployment,) = [o for o in objects if o["kind"] == "Deployment" and o["metadata"]["name"] == "openrag-openrag"]
    (container,) = [c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "openrag"]
    return container


def test_the_api_reads_the_port_variable_the_chart_sets() -> None:
    """The chart pins the embedded Ray's port through this variable; renamed on
    either side, Ray falls back to a random port and the PodMonitor scrapes a
    port nothing listens on."""
    main = (ROOT / "openrag" / "api" / "main.py").read_text(encoding="utf-8")
    assert 'os.environ.get("RAY_METRICS_EXPORT_PORT"' in main
    assert "name: RAY_METRICS_EXPORT_PORT" in _template("openrag.yaml")


@requires_helm
def test_the_embedded_ray_pod_monitor_scrapes_the_port_the_api_pod_pins(tmp_path: Path) -> None:
    """With ray.enabled=false the only Ray node runs inside the openrag pod. The
    PodMonitor must select that pod alone, name a port it declares, and that
    port must be the one Ray is told to export on."""
    objects = _objects(_chart(tmp_path), *EMBEDDED_RAY_MONITOR)
    (monitor,) = [obj for obj in objects if obj["kind"] == "PodMonitor"]
    (endpoint,) = monitor["spec"]["podMetricsEndpoints"]

    selected = _selected(_pods(objects), monitor["spec"]["selector"]["matchLabels"])
    assert [name for name, _, _ in selected] == ["Deployment/openrag-openrag"]
    container = _openrag_container(objects)
    named = [p["containerPort"] for p in container["ports"] if p.get("name") == endpoint["port"]]
    env = {item["name"]: item["value"] for item in container.get("env", [])}
    assert named == [_ray_metrics_port()]
    assert env["RAY_METRICS_EXPORT_PORT"] == str(_ray_metrics_port())
    assert {
        "sourceLabels": ["__name__"],
        "regex": "ray_(openrag_.+)",
        "targetLabel": "__name__",
        "replacement": "$1",
    } in (endpoint["metricRelabelings"])


@requires_helm
def test_the_embedded_ray_metrics_policy_opens_the_port_on_the_api_pod_only(tmp_path: Path) -> None:
    objects = _objects(
        _chart(tmp_path),
        *EMBEDDED_RAY_MONITOR,
        "--set-json",
        f"networkPolicy.metricsFrom={json.dumps(METRICS_FROM)}",
    )
    (policy,) = [
        p for p in objects if p["kind"] == "NetworkPolicy" and p["metadata"]["name"] == "openrag-openrag-ray-metrics"
    ]
    (rule,) = policy["spec"]["ingress"]
    assert rule["from"] == METRICS_FROM
    assert [entry["port"] for entry in rule["ports"]] == [_ray_metrics_port()]
    selected = _selected(_pods(objects), policy["spec"]["podSelector"]["matchLabels"])
    assert [name for name, _, _ in selected] == ["Deployment/openrag-openrag"]


@requires_helm
def test_a_ray_address_that_renders_empty_is_still_embedded_ray(tmp_path: Path) -> None:
    """configmap-env renders env values through tpl, so what the API receives is
    the rendered value: an expression that renders empty means embedded Ray."""
    objects = _objects(
        _chart(tmp_path),
        *EMBEDDED_RAY_MONITOR,
        "--set-json",
        'env.config.RAY_ADDRESS="{{ if false }}ray://x:10001{{ end }}"',
    )
    assert "ray-metrics" in [p.get("name") for p in _openrag_container(objects)["ports"]]
    assert [o["metadata"]["name"] for o in objects if o["kind"] == "PodMonitor"] == ["openrag-openrag-ray"]


@requires_helm
def test_a_ray_address_rendered_from_an_expression_is_external(tmp_path: Path) -> None:
    objects = _objects(
        _chart(tmp_path), *BUNDLED, "--set", "env.config.RAY_ADDRESS=ray://{{ .Release.Name }}-head:10001"
    )
    assert "ray-metrics" not in [p.get("name") for p in _openrag_container(objects)["ports"]]
    assert not [o for o in objects if o["kind"] == "PodMonitor"]


@requires_helm
@pytest.mark.parametrize(
    "serve",
    [[], ["--set-string", "env.config.ENABLE_RAY_SERVE=true"]],
    ids=["uvicorn", "ray-serve"],
)
def test_a_ray_cluster_given_to_no_api_is_refused(tmp_path: Path, serve: list[str]) -> None:
    """ray.enabled=true without a RAY_ADDRESS: the API starts its own Ray inside
    its pod, and Ray Serve with it, so the probes and the Ingress reach a head
    that serves nothing (#1552). The RayCluster does no work, and the Ray
    PodMonitor scrapes a cluster holding none of the indexing metrics. Refused,
    naming the fix."""
    result = _render(_chart(tmp_path), "--set", "ray.enabled=true", *serve)
    assert result.returncode != 0
    assert "ray.enabled=true without a RAY_ADDRESS" in result.stderr
    assert "Set RAY_ADDRESS: ray://openrag-raycluster-head-svc:10001 where you set it" in result.stderr


@requires_helm
@pytest.mark.parametrize(
    "api",
    [
        ["--set", "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001"],
        ["--set", "env.secrets.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001"],
        [
            "--set-string",
            "env.config.ENABLE_RAY_SERVE=true",
            "--set",
            "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001",
        ],
    ],
    ids=["address-in-config", "address-in-secrets", "ray-serve-with-address"],
)
def test_a_ray_cluster_the_api_uses_renders(tmp_path: Path, api: list[str]) -> None:
    result = _render(_chart(tmp_path), "--set", "ray.enabled=true", *api)
    assert result.returncode == 0, result.stderr


@requires_helm
@pytest.mark.parametrize(
    "api",
    [
        # The address the API would see, not the raw value: an expression that
        # renders empty gives it none.
        ["--set-json", 'env.config.RAY_ADDRESS="{{ if false }}ray://x:10001{{ end }}"'],
        # ray.externalCluster says the cluster is outside this release; with
        # ray.enabled=true the cluster is this release's, so it does not count.
        ["--set", "ray.externalCluster=true"],
        # Ray Serve is no exception: it runs on whatever Ray the API joins.
        ["--set-string", "env.config.ENABLE_RAY_SERVE=true", "--set", "ray.externalCluster=true"],
        # An address only in a Secret the chart cannot read gives it none.
        ["--set-string", "env.config.ENABLE_RAY_SERVE=true", "--set", "env.existingSecret=mine"],
    ],
    ids=["address-renders-empty", "external-cluster-flag", "serve-external-cluster-flag", "serve-existing-secret"],
)
def test_a_ray_cluster_is_still_refused_without_an_address_the_api_sees(tmp_path: Path, api: list[str]) -> None:
    result = _render(_chart(tmp_path), "--set", "ray.enabled=true", *api)
    assert result.returncode != 0
    assert "ray.enabled=true without a RAY_ADDRESS" in result.stderr


@requires_helm
@pytest.mark.parametrize(
    ("sources", "refused"),
    [
        # The pod reads the Secret after the ConfigMap: a key in both takes the
        # Secret's value, so an empty one there gives the API no address.
        (
            [
                "--set",
                "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001",
                "--set",
                "env.secrets.RAY_ADDRESS=",
            ],
            True,
        ),
        (
            [
                "--set",
                "env.config.RAY_ADDRESS=",
                "--set",
                "env.secrets.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001",
            ],
            False,
        ),
        # With env.existingSecret the chart renders no Secret of its own, so
        # env.secrets never reaches the pod: only env.config counts.
        (
            [
                "--set",
                "env.existingSecret=mine",
                "--set",
                "env.secrets.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001",
            ],
            True,
        ),
        (
            [
                "--set",
                "env.existingSecret=mine",
                "--set",
                "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001",
                "--set",
                "env.secrets.RAY_ADDRESS=",
            ],
            False,
        ),
    ],
    ids=["secret-empty-wins", "secret-address-wins", "existing-secret-ignores-values", "existing-secret-reads-config"],
)
def test_the_address_is_read_where_the_api_reads_it(tmp_path: Path, sources: list[str], refused: bool) -> None:
    result = _render(_chart(tmp_path), "--set", "ray.enabled=true", *sources)
    assert (result.returncode != 0) is refused, result.stderr
    if refused:
        assert "ray.enabled=true without a RAY_ADDRESS" in result.stderr


@requires_helm
def test_the_production_values_run_the_api_against_the_ray_cluster(tmp_path: Path) -> None:
    """values-linagora.yaml runs the API under uvicorn in the openrag pods, attached
    through RAY_ADDRESS to the RayCluster, not to a Ray started inside the pod
    (#1552): the Ingress targets the openrag Service, and the head's Serve port
    stays closed."""
    # The overlay configures the Ingress; the deployment turns it on.
    values = [
        "-f",
        str(CHART_DIR / "values-linagora.yaml"),
        "--set",
        "openrag.ingress.enabled=true",
        "--set",
        "openrag.ingress.host=rag.example.com",
    ]
    for fullname, extra in (("openrag", []), ("rag", ["--set", "fullnameOverride=rag"])):
        objects = _objects(_chart(tmp_path / fullname), *values, *extra)
        env = next(o["data"] for o in objects if o["kind"] == "ConfigMap" and "ENABLE_RAY_SERVE" in o.get("data", {}))
        assert env["ENABLE_RAY_SERVE"] == "false"
        assert env["RAY_ADDRESS"] == f"ray://{fullname}-raycluster-head-svc:10001"
        ingress = next(o for o in objects if o["kind"] == "Ingress" and o["metadata"]["name"] == f"{fullname}-openrag")
        backend = ingress["spec"]["rules"][0]["http"]["paths"][-1]["backend"]["service"]
        assert backend == {"name": f"{fullname}-openrag", "port": {"name": "openrag"}}
        assert f"{fullname}-ray-serve" not in [o["metadata"]["name"] for o in objects if o["kind"] == "NetworkPolicy"]
        # uvicorn answers in the openrag pod: HTTP probes and a scrape there, not the
        # exec probes against the head that Ray Serve needs.
        (deployment,) = [
            o for o in objects if o["kind"] == "Deployment" and o["metadata"]["name"] == f"{fullname}-openrag"
        ]
        (container,) = [c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "openrag"]
        for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
            assert container[probe]["httpGet"]["port"] == "openrag"
        assert deployment["spec"]["template"]["metadata"]["annotations"]["prometheus.io/scrape"] == "true"


@requires_helm
@pytest.mark.parametrize(
    ("values", "refused"),
    [
        # values-linagora.yaml with ray.enabled=false on top: its RAY_ADDRESS names
        # the head Service of a RayCluster the chart no longer renders.
        (["-f", str(CHART_DIR / "values-linagora.yaml"), "--set", "ray.enabled=false"], True),
        (["--set", "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc.rag.svc.cluster.local:10001"], True),
        (["--set", "fullnameOverride=x", "--set", "env.config.RAY_ADDRESS=ray://x-raycluster-head-svc:10001"], True),
        # DNS is case-insensitive, and the root's trailing dot names the same host.
        (["--set", "env.config.RAY_ADDRESS=ray://OPENRAG-RAYCLUSTER-HEAD-SVC:10001"], True),
        (["--set", "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc.rag.:10001"], True),
        # The same name in another namespace is another release's cluster.
        (["--set", "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc.other:10001"], False),
        (["--set", "env.config.RAY_ADDRESS=ray://my-head:10001"], False),
    ],
    ids=["overlay", "own-head-fqdn", "own-head-fullname", "uppercase", "trailing-dot", "other-namespace", "external"],
)
def test_an_address_naming_the_unrendered_head_is_refused(tmp_path: Path, values: list[str], refused: bool) -> None:
    result = _render(_chart(tmp_path), *values)
    assert (result.returncode != 0) is refused, result.stderr
    if refused:
        assert "that is the head Service of this release's RayCluster" in result.stderr
        # The Service it names, not the value, which may come from env.secrets.
        assert "RAY_ADDRESS=" not in result.stderr
        assert (
            'set RAY_ADDRESS: "" where you set it (env.config, or env.secrets, whose value wins) to run the embedded Ray'
            in result.stderr
        )


def _values_file(tmp_path: Path, text: str) -> list[str]:
    path = tmp_path / "values-override.yaml"
    path.write_text(text, encoding="utf-8")
    return ["-f", str(path)]


OVERLAY = ["-f", str(CHART_DIR / "values-linagora.yaml")]
NULL_ADDRESS = "env:\n  config:\n    RAY_ADDRESS: null\n"


@requires_helm
@pytest.mark.parametrize(
    ("values", "override", "key"),
    [
        # Helm keeps a null for a key the chart's values.yaml doesn't define, as
        # RAY_ADDRESS: the overlay's address taken away in a second values file,
        # without the RayCluster, with it (a blank value is a null), or with
        # several replicas: no guard may be passed by the string "<nil>".
        (OVERLAY, "ray:\n  enabled: false\n" + NULL_ADDRESS, "config.RAY_ADDRESS"),
        (OVERLAY, "env:\n  config:\n    RAY_ADDRESS:\n", "config.RAY_ADDRESS"),
        ([*OVERLAY, "--set", "openrag.replicas=2"], "ray:\n  enabled: false\n" + NULL_ADDRESS, "config.RAY_ADDRESS"),
        (["--set", "env.config.RAY_ADDRESS=null"], None, "config.RAY_ADDRESS"),
        (["--set", "env.secrets.SOME_KEY=null"], None, "secrets.SOME_KEY"),
    ],
    ids=["overlay-without-ray", "overlay-blank", "overlay-replicas", "set-null", "secret"],
)
def test_a_null_env_value_is_refused(tmp_path: Path, values: list[str], override: str | None, key: str) -> None:
    """A null would reach the pods as the string "<nil>": the API would take it
    for a Ray address. Refused, naming the key and the fix."""
    extra = _values_file(tmp_path, override) if override else []
    result = _render(_chart(tmp_path), *values, *extra)
    assert result.returncode != 0
    assert f'env.{key} is null, which would reach the pods as the string "<nil>": set it to ""' in result.stderr


@requires_helm
@pytest.mark.parametrize(
    "source",
    [
        ["--set", "env.existingSecret=mine"],
        [
            "--set",
            "env.secretsProvider.type=externalSecret",
            "--set",
            "env.secretsProvider.externalSecret.secretStoreRef.name=store",
            "--set",
            "env.secretsProvider.externalSecret.dataFrom[0].extract.key=openrag",
        ],
    ],
    ids=["existing-secret", "external-secret"],
)
def test_env_secrets_the_chart_does_not_render_are_not_read(tmp_path: Path, source: list[str]) -> None:
    """When the chart doesn't render the Secret, env.secrets reaches no pod: a null
    there is harmless, and an ENABLE_RAY_SERVE or RAY_ADDRESS there changes
    neither the probes nor the guards."""
    values = [*source, "--set", "env.secrets.SOME_KEY=null", "--set-string", "env.secrets.ENABLE_RAY_SERVE=True"]
    values += ["--set", "env.secrets.RAY_ADDRESS=ray://other-head:10001"]
    container = _openrag_container(_objects(_chart(tmp_path), *SHARED_RAY_CLUSTER, *values))
    assert "httpGet" in container["startupProbe"]


@requires_helm
def test_an_empty_address_on_the_overlay_runs_the_embedded_ray(tmp_path: Path) -> None:
    """RAY_ADDRESS: "" takes the overlay's address away: the API starts the embedded
    Ray (as Ray itself does on an empty RAY_ADDRESS), and its guards apply."""
    values = [
        "-f",
        str(CHART_DIR / "values-linagora.yaml"),
        *_values_file(tmp_path, 'ray:\n  enabled: false\nenv:\n  config:\n    RAY_ADDRESS: ""\n'),
    ]
    container = _openrag_container(_objects(_chart(tmp_path / "one"), *values))
    assert "ray-metrics" in [p.get("name") for p in container["ports"]]
    result = _render(_chart(tmp_path / "two"), *values, "--set", "openrag.replicas=2")
    assert result.returncode != 0
    assert "openrag.replicas=2 with the embedded Ray" in result.stderr


SHARED_RAY_CLUSTER = [
    "--set",
    "ray.enabled=true",
    "--set",
    "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001",
]


def test_the_container_starts_ray_serve_on_exactly_true() -> None:
    """The chart renders the Serve probes and Ingress on the same rule the
    entrypoint starts Serve on: if this changes, openrag-stack.rayServeEnabled
    must follow."""
    entrypoint = (ROOT / "infra" / "scripts" / "entrypoint.sh").read_text(encoding="utf-8")
    assert '[[ "${ENABLE_RAY_SERVE}" == "true" ]]' in entrypoint


@requires_helm
@pytest.mark.parametrize(
    ("switch", "serve"),
    [
        (["--set-string", "env.config.ENABLE_RAY_SERVE=true"], True),
        (["--set", "env.config.ENABLE_RAY_SERVE=true"], True),
        (["--set-string", "env.secrets.ENABLE_RAY_SERVE=true"], True),
        (["--set-string", "env.config.ENABLE_RAY_SERVE=false"], False),
        (["--set-string", "env.config.ENABLE_RAY_SERVE=False"], False),
        (["--set-string", "env.config.ENABLE_RAY_SERVE=0"], False),
        (["--set-string", "env.config.ENABLE_RAY_SERVE=no"], False),
        (["--set-string", "env.config.ENABLE_RAY_SERVE="], False),
    ],
    ids=["string", "boolean", "secret", "false", "False", "0", "no", "blank"],
)
def test_ray_serve_renders_on_the_value_the_container_reads(tmp_path: Path, switch: list[str], serve: bool) -> None:
    container = _openrag_container(_objects(_chart(tmp_path / "cluster"), *SHARED_RAY_CLUSTER, *switch))
    assert ("exec" in container["startupProbe"]) is serve
    result = _render(_chart(tmp_path / "alone"), *switch)
    assert (result.returncode != 0) is serve, result.stderr
    if serve:
        assert "ENABLE_RAY_SERVE=true requires ray.enabled=true" in result.stderr


@requires_helm
@pytest.mark.parametrize("value", ["True", "TRUE", "1", "yes", "on"])
def test_a_ray_serve_value_the_container_and_the_app_read_apart_is_refused(tmp_path: Path, value: str) -> None:
    """The entrypoint would start uvicorn while the app's loader reads Ray Serve on
    (True, 1, yes), or refuses to start (on): either way the chart can't tell
    which probes and Ingress the pod needs."""
    switch = ["--set-string", f"env.config.ENABLE_RAY_SERVE={value}"]
    result = _render(_chart(tmp_path), *SHARED_RAY_CLUSTER, *switch)
    assert result.returncode != 0
    assert f'ENABLE_RAY_SERVE is "{value}": set it to true or false.' in result.stderr


@requires_helm
@pytest.mark.parametrize("serve", [False, True], ids=["uvicorn", "serve"])
@pytest.mark.parametrize(
    ("address", "where", "refused"),
    [
        ("ray://other-head:10001", "config", True),
        ("ray://other-head:10001", "secrets", True),
        ("auto", "config", True),
        # The API joins as a Ray Client: ray://, lowercase, on the client port.
        ("RAY://openrag-raycluster-head-svc:10001", "config", True),
        ("openrag-raycluster-head-svc:10001", "config", True),
        ("ray://openrag-raycluster-head-svc:6379", "config", True),
        ("ray://openrag-raycluster-head-svc:10001/", "config", True),
        ("ray://openrag-raycluster-head-svc", "config", True),
        ("ray://openrag-raycluster-head-svc.:10001", "config", True),
        ("ray://openrag-raycluster-head-svc.rag.svc.cluster.local.:10001", "config", False),
        ("ray://10.0.0.5:10001", "config", True),
        ("ray://OPENRAG-RAYCLUSTER-HEAD-SVC.rag.svc.corp.example.:10001", "config", False),
        ("ray://openrag-raycluster-head-svc.other:10001", "config", True),
        ("ray://openrag-raycluster-head-svc.rag.svc.cluster.local:10001", "config", False),
        ('ray://{{ include "openrag-stack.fullname" . }}-raycluster-head-svc:10001', "config", False),
    ],
    ids=[
        "other-cluster",
        "other-cluster-secret",
        "auto",
        "uppercase-scheme",
        "no-scheme",
        "gcs-port",
        "trailing-slash",
        "no-port",
        "short-name-trailing-dot",
        "absolute-fqdn",
        "cluster-ip",
        "custom-domain",
        "other-namespace",
        "own-head-fqdn",
        "own-head-template",
    ],
)
def test_the_ray_cluster_must_be_the_one_the_api_joins(
    tmp_path: Path, address: str, where: str, refused: bool, serve: bool
) -> None:
    """With the RayCluster, the API joining another cluster leaves it doing no
    work, its PodMonitor scraping none of the indexing metrics, and under Ray
    Serve the head the probes and the Ingress target serving nothing."""
    values = ["--set", "ray.enabled=true", "--set-json", f"env.{where}.RAY_ADDRESS={json.dumps(address)}"]
    if serve:
        values += ["--set-string", "env.config.ENABLE_RAY_SERVE=true"]
    result = _render(_chart(tmp_path), *values)
    assert (result.returncode != 0) is refused, result.stderr
    if refused:
        assert "ray.enabled=true with a RAY_ADDRESS that isn't ray://openrag-raycluster-head-svc:10001" in result.stderr


@requires_helm
def test_an_external_cluster_goes_without_the_ray_cluster(tmp_path: Path) -> None:
    result = _render(_chart(tmp_path), "--set", "env.config.RAY_ADDRESS=ray://other-head:10001")
    assert result.returncode == 0, result.stderr


@requires_helm
@pytest.mark.parametrize("where", ["config", "secrets"])
@pytest.mark.parametrize(("port", "refused"), [("8000", True), ("", True), ("80", False)])
def test_ray_serve_must_bind_the_port_the_chart_targets(tmp_path: Path, port: str, refused: bool, where: str) -> None:
    """The head's ray-serve port, the Serve probes and the Ingress are port 80; the
    app binds Serve to RAY_SERVE_PORT, 8080 when unset."""
    serve = [*SHARED_RAY_CLUSTER, "--set-string", "env.config.ENABLE_RAY_SERVE=true"]
    result = _render(_chart(tmp_path / "serve"), *serve, "--set-string", f"env.{where}.RAY_SERVE_PORT={port}")
    assert (result.returncode != 0) is refused, result.stderr
    if refused:
        assert f'ENABLE_RAY_SERVE=true with RAY_SERVE_PORT "{port}"' in result.stderr
    uvicorn = _render(
        _chart(tmp_path / "uvicorn"), *SHARED_RAY_CLUSTER, "--set-string", f"env.config.RAY_SERVE_PORT={port}"
    )
    assert uvicorn.returncode == 0, uvicorn.stderr


@requires_helm
@pytest.mark.parametrize("address", ["ray://my-head:10001 ", " ray://my-head:10001", "ray://my-head:10001\n"])
def test_an_address_with_surrounding_whitespace_is_refused(tmp_path: Path, address: str) -> None:
    """The guards read the address trimmed, the API passes it to Ray untouched."""
    result = _render(_chart(tmp_path), "--set-json", f"env.config.RAY_ADDRESS={json.dumps(address)}")
    assert result.returncode != 0
    assert "RAY_ADDRESS starts or ends with whitespace" in result.stderr


@requires_helm
def test_external_cluster_is_ignored_with_the_charts_own_ray_cluster(tmp_path: Path) -> None:
    """With ray.enabled=true the RayCluster is this release's: its PodMonitor
    stays, whatever ray.externalCluster says."""
    objects = _objects(_chart(tmp_path), *RAY_MONITOR, "--set", "ray.externalCluster=true")
    assert [o["metadata"]["name"] for o in objects if o["kind"] == "PodMonitor"] == ["openrag-raycluster"]


@requires_helm
def test_a_ray_cluster_leaves_the_api_pod_without_a_ray_port(tmp_path: Path) -> None:
    """With ray.enabled=true (and the API pointed at the RayCluster) the API starts
    no Ray of its own; a declared port there would be a target that is always down."""
    container = _openrag_container(_objects(_chart(tmp_path), *RAY_MONITOR))
    assert "ray-metrics" not in [p.get("name") for p in container["ports"]]
    assert "RAY_METRICS_EXPORT_PORT" not in [item["name"] for item in container.get("env", [])]


@requires_helm
@pytest.mark.parametrize("ray", ["false", "true"], ids=["embedded", "raycluster"])
def test_the_bundled_stack_scrapes_ray(tmp_path: Path, ray: str) -> None:
    """The ingestion series exist on Ray's endpoint only: a bundled stack that
    scrapes the API alone leaves the ingestion alerts unable to fire."""
    objects = _objects(
        _chart(tmp_path),
        *(RAY_CLUSTER if ray == "true" else ["--set", "ray.enabled=false"]),
        "--set",
        "monitoring.bundled=true",
        "--set",
        "env.secrets.METRICS_TOKEN=unit-test-metrics-token",
    )
    assert [o["metadata"]["name"] for o in objects if o["kind"] == "PodMonitor"] == [
        "openrag-raycluster" if ray == "true" else "openrag-openrag-ray"
    ]


@requires_helm
def test_no_ray_pod_monitor_by_default(tmp_path: Path) -> None:
    assert not [o for o in _objects(_chart(tmp_path)) if o["kind"] == "PodMonitor"]


@requires_helm
def test_the_notes_warn_about_an_unlabelled_embedded_ray_monitor(tmp_path: Path) -> None:
    assert "⚠  ray.metrics.podMonitor.labels is empty" in _notes(tmp_path, *EMBEDDED_RAY_MONITOR)


EXTERNAL_RAY = {
    "config": ["--set", "env.config.RAY_ADDRESS=ray://external-head:10001"],
    "secrets": ["--set", "env.secrets.RAY_ADDRESS=ray://external-head:10001"],
    # RAY_ADDRESS from env.existingSecret or an external secrets provider: the
    # chart cannot read it, so the operator says so.
    "flag": ["--set", "ray.externalCluster=true"],
}
BUNDLED = ["--set", "monitoring.bundled=true", "--set", "env.secrets.METRICS_TOKEN=unit-test-metrics-token"]


@requires_helm
@pytest.mark.parametrize("source", sorted(EXTERNAL_RAY))
def test_an_external_ray_cluster_gets_no_embedded_ray_port_monitor_or_policy(tmp_path: Path, source: str) -> None:
    """With RAY_ADDRESS set the API attaches to that cluster and starts no metrics
    agent: a port, monitor or policy for the embedded Ray would be a target that is
    always down, and OpenRagTargetDown would page for it."""
    objects = _objects(
        _chart(tmp_path),
        *EXTERNAL_RAY[source],
        *BUNDLED,
        "--set-json",
        f"networkPolicy.metricsFrom={json.dumps(METRICS_FROM)}",
    )
    container = _openrag_container(objects)
    assert "ray-metrics" not in [p.get("name") for p in container["ports"]]
    assert "RAY_METRICS_EXPORT_PORT" not in [item["name"] for item in container.get("env", [])]
    assert not [o for o in objects if o["kind"] == "PodMonitor"]
    assert "openrag-openrag-ray-metrics" not in [o["metadata"]["name"] for o in objects if o["kind"] == "NetworkPolicy"]


@requires_helm
@pytest.mark.parametrize("source", sorted(EXTERNAL_RAY))
def test_a_ray_pod_monitor_over_an_external_cluster_fails_the_render(tmp_path: Path, source: str) -> None:
    result = _render(_chart(tmp_path), *EMBEDDED_RAY_MONITOR, *EXTERNAL_RAY[source])

    assert result.returncode != 0
    assert "ray.metrics.podMonitor.enabled with ray.enabled=false and an external Ray cluster" in result.stderr


@requires_helm
def test_the_notes_say_the_bundled_stack_does_not_scrape_an_external_ray(tmp_path: Path) -> None:
    notes = _notes(tmp_path, *EXTERNAL_RAY["config"], *BUNDLED)

    assert "The API attaches to an external Ray cluster (RAY_ADDRESS)" in notes


UNREADABLE_SECRET_HINT = "the API's environment comes from a Secret the chart cannot read"


@requires_helm
@pytest.mark.parametrize(
    ("extra", "hinted"),
    [
        # The chart pins 8090 and scrapes the embedded Ray, but a RAY_ADDRESS in
        # that Secret would attach the API elsewhere: OpenRagTargetDown would fire.
        (["--set", "env.existingSecret=mine"], True),
        # The chart renders the Secret itself and reads RAY_ADDRESS from it.
        ([], False),
        # The operator already said the cluster is external: nothing is scraped.
        (["--set", "env.existingSecret=mine", "--set", "ray.externalCluster=true"], False),
    ],
    ids=["existing-secret", "chart-secret", "external-cluster-flag"],
)
def test_the_notes_warn_when_the_embedded_ray_address_is_unreadable(
    tmp_path: Path, extra: list[str], hinted: bool
) -> None:
    assert (UNREADABLE_SECRET_HINT in _notes(tmp_path, *BUNDLED, *extra)) is hinted


@requires_helm
def test_the_notes_stay_quiet_about_ray_address_for_the_embedded_ray(tmp_path: Path) -> None:
    assert "attaches to an external Ray cluster" not in _notes(tmp_path, *BUNDLED)


@requires_datastore_charts
def test_no_postgres_policy_of_the_subchart_is_rendered(tmp_path: Path) -> None:
    """Under replication the read replicas get their own copy of bitnami's
    allow-any policy, and NetworkPolicies add up: the chart's rules decide only
    while no other policy selects the pods."""
    objects = _objects(_chart(tmp_path, *DATASTORES), *EVERY_EXPORTER, "--set", "postgresql.architecture=replication")
    policies = [obj for obj in objects if obj["kind"] == "NetworkPolicy"]

    assert policies
    for policy in policies:
        assert policy["metadata"]["labels"]["helm.sh/chart"].startswith("openrag-stack-"), policy["metadata"]["name"]


@requires_helm
@pytest.mark.parametrize(
    ("args", "error"),
    [
        (
            ["--set", "postgresql.metrics.serviceMonitor.enabled=true"],
            "postgresql.metrics.serviceMonitor.enabled requires postgresql.metrics.enabled=true",
        ),
        (
            ["--set", "milvus.metrics.enabled=false", "--set", "milvus.metrics.serviceMonitor.enabled=true"],
            "milvus.metrics.serviceMonitor.enabled requires milvus.metrics.enabled=true",
        ),
        (
            ["--set", "postgresql.metrics.enabled=true"],
            "postgresql.metrics.enabled requires postgresql.auth.postgresPassword or postgresql.auth.existingSecret",
        ),
    ],
    ids=["postgres-monitor", "milvus-monitor", "postgres-password"],
)
def test_settings_that_would_scrape_nothing_fail_the_render(tmp_path: Path, args: list[str], error: str) -> None:
    result = _render(_chart(tmp_path), *args)

    assert result.returncode != 0
    assert error in result.stderr


@requires_helm
@pytest.mark.parametrize(
    "credential",
    [POSTGRES_SUPERUSER, ["--set", "postgresql.auth.existingSecret=postgres-credentials"]],
    ids=["password", "existing-secret"],
)
def test_the_postgres_exporter_renders_with_a_fixed_superuser_password(tmp_path: Path, credential: list[str]) -> None:
    """Either one survives a render that cannot read the live Secret."""
    result = _render(_chart(tmp_path), "--set", "postgresql.metrics.enabled=true", *credential)

    assert result.returncode == 0, result.stderr


DEFAULT_DENY_LOOKUP = (
    'lookup "networking.k8s.io/v1" "NetworkPolicy" .Release.Namespace '
    '(printf "%s-default-deny" (include "openrag-stack.fullname" .))'
)


def _notes(tmp_path: Path, *args: str, default_deny_chart: str | None = None) -> str:
    """`helm template` never prints NOTES.txt, so it is rendered under a second
    name, indented under a block scalar so that Helm parses it as YAML. It looks
    nothing up either, so `default_deny_chart` stands in for the helm.sh/chart
    label of the live default-deny policy."""
    chart = _chart(tmp_path)
    notes = (chart / "templates" / "NOTES.txt").read_text(encoding="utf-8")
    if default_deny_chart is not None:
        assert notes.count(DEFAULT_DENY_LOOKUP) == 1, "NOTES.txt no longer looks up the default-deny policy"
        live = f'(dict "metadata" (dict "labels" (dict "helm.sh/chart" "{default_deny_chart}")))'
        notes = notes.replace(DEFAULT_DENY_LOOKUP, live)
    (chart / "templates" / "notes-under-test.yaml").write_text("notes: |\n" + indent(notes, "  "), encoding="utf-8")

    result = _render(chart, *args, "-s", "templates/notes-under-test.yaml")

    assert result.returncode == 0, result.stderr
    return yaml.safe_load(result.stdout)["notes"]


@requires_helm
def test_the_notes_warn_about_unlabelled_monitors_and_an_empty_metrics_from(tmp_path: Path) -> None:
    notes = _notes(tmp_path, *EVERY_MONITOR)

    assert "⚠  ray.metrics.podMonitor.labels is empty" in notes
    assert "⚠  postgresql.metrics.serviceMonitor.labels is empty" in notes
    assert "⚠  milvus.metrics.serviceMonitor.additionalLabels is empty" in notes
    assert "⚠  networkPolicy.metricsFrom is empty" in notes


@requires_helm
def test_the_notes_do_not_warn_under_the_bundled_prometheus(tmp_path: Path) -> None:
    """It runs in the release namespace and selects every monitor. Warnings it
    does not need teach operators to skip the ones that matter."""
    notes = _notes(
        tmp_path,
        *EVERY_MONITOR,
        "--set",
        "monitoring.bundled=true",
        "--set",
        "env.secrets.METRICS_TOKEN=unit-test-metrics-token",
    )

    assert "Datastore metrics" in notes
    assert "⚠" not in notes.split("Datastore metrics", 1)[1].split("Monitoring (bundled", 1)[0]


@requires_helm
def test_an_upgrade_names_the_ray_workers_to_recreate_and_leaves_the_head(tmp_path: Path) -> None:
    """Every Ray install is affected, whether or not it scrapes anything."""
    notes = _notes(
        tmp_path,
        "--is-upgrade",
        *RAY_CLUSTER,
        "--set",
        "fullnameOverride=rag",
        "--set",
        "env.config.RAY_ADDRESS=ray://rag-raycluster-head-svc:10001",
    )

    assert "kubectl delete pod -n rag -l ray.io/cluster=rag-raycluster,ray.io/node-type=worker" in notes
    assert 'Postgres now accepts connections only from namespace "rag"' in notes


@requires_helm
def test_a_first_install_prints_no_upgrade_steps(tmp_path: Path) -> None:
    assert "Upgrading from chart" not in _notes(tmp_path, *RAY_CLUSTER)


@requires_helm
@pytest.mark.parametrize(
    ("upgraded_from", "printed"),
    [
        ("openrag-stack-0.6.4", True),
        ("openrag-stack-0.6.6-dev", True),
        ("openrag-stack-0.6.7-dev", False),
        ("openrag-stack-0.6.7", False),
        ("openrag-stack-0.7.0", False),
        ("not-a-chart-version", True),
    ],
)
def test_the_upgrade_steps_print_only_when_upgrading_from_0_6_6_or_earlier(
    tmp_path: Path, upgraded_from: str, printed: bool
) -> None:
    """Every release bumps the chart version, so steps scoped to the current
    version would be gone before a stable release carried them. It is the
    version upgraded from that decides, and one that cannot be read prints them."""
    notes = _notes(tmp_path, "--is-upgrade", *RAY_CLUSTER, default_deny_chart=upgraded_from)

    assert ("Upgrading from chart 0.6.6 or earlier" in notes) is printed


@requires_helm
def test_the_default_deny_policy_carries_the_chart_version_the_notes_read(tmp_path: Path) -> None:
    """Renamed or unlabelled, the policy is not found, and every upgrade prints
    the 0.6.7 steps again."""
    version = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))["version"]
    objects = _objects(_chart(tmp_path), "--set", "fullnameOverride=rag")

    (policy,) = [o for o in objects if o["kind"] == "NetworkPolicy" and o["metadata"]["name"] == "rag-default-deny"]
    assert policy["metadata"]["labels"]["helm.sh/chart"] == f"openrag-stack-{version}"


RAY_SERVE = [*RAY_CLUSTER, "--set-string", "env.config.ENABLE_RAY_SERVE=true"]


def _ray_serve_policies(objects: list[dict]) -> list[dict]:
    return [o for o in objects if o["kind"] == "NetworkPolicy" and o["metadata"]["name"] == "openrag-ray-serve"]


INGRESS_ON = ["--set", "openrag.ingress.enabled=true", "--set", "openrag.ingress.host=rag.example"]


@requires_helm
def test_ray_serve_opens_the_heads_serve_port_to_the_ingress(tmp_path: Path) -> None:
    """Under Ray Serve the Ingress targets the head's ray-serve port, which the
    default-deny policy only admits from this namespace (#1552). It is opened on
    the head pod alone: its Ray client, GCS and dashboard ports stay closed."""
    objects = _objects(_chart(tmp_path), *RAY_SERVE, *INGRESS_ON)
    [policy] = _ray_serve_policies(objects)
    assert policy["spec"]["podSelector"] == {
        "matchLabels": {"ray.io/cluster": "openrag-raycluster", "ray.io/node-type": "head"}
    }
    assert policy["spec"]["ingress"] == [{"ports": [{"port": "ray-serve", "protocol": "TCP"}]}]
    # The port it names is the one the Ingress and the head container use.
    ingress = next(o for o in objects if o["kind"] == "Ingress" and o["metadata"]["name"] == "openrag-openrag")
    assert ingress["spec"]["rules"][0]["http"]["paths"][-1]["backend"]["service"]["port"]["name"] == "ray-serve"
    cluster = next(o for o in objects if o["kind"] == "RayCluster")
    head = cluster["spec"]["headGroupSpec"]["template"]["spec"]["containers"][0]
    assert "ray-serve" in [p["name"] for p in head["ports"]]


@requires_helm
def test_the_serve_port_opens_to_the_listed_sources_only(tmp_path: Path) -> None:
    peer = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}}}
    objects = _objects(
        _chart(tmp_path), *RAY_SERVE, *INGRESS_ON, "--set-json", f"networkPolicy.rayServe.from=[{json.dumps(peer)}]"
    )
    [policy] = _ray_serve_policies(objects)
    assert policy["spec"]["ingress"] == [{"ports": [{"port": "ray-serve", "protocol": "TCP"}], "from": [peer]}]


@requires_helm
@pytest.mark.parametrize(
    "values",
    [
        [*RAY_CLUSTER, *INGRESS_ON],
        [*RAY_SERVE, *INGRESS_ON, "--set", "networkPolicy.enabled=false"],
        [*RAY_SERVE, *INGRESS_ON, "--set", "networkPolicy.rayServe.enabled=false"],
        # Nothing outside the namespace needs the port without the API Ingress.
        RAY_SERVE,
    ],
    ids=["uvicorn-api", "no-network-policy", "switched-off", "no-ingress"],
)
def test_the_serve_port_stays_closed_unless_the_ingress_needs_it(tmp_path: Path, values: list[str]) -> None:
    assert not _ray_serve_policies(_objects(_chart(tmp_path), *values))
