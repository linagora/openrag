"""The chart's ``uploadStore`` and per-volume access modes.

``uploadStore`` renders ``UPLOAD_STORE`` and the S3 settings into the env
ConfigMap, which the openrag pods and every Ray pod read, so the API and the
workers use one store. With ``s3`` the Ray pods no longer mount the data
volume: the uploads are in the bucket, and nothing else reads ``DATA_DIR``.
The openrag pods keep it unless told otherwise, for the migration script and a
rollback.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from textwrap import indent

import pytest
import yaml
from core.config.loader import load_config

ROOT = Path(__file__).resolve().parents[3]
CHART_DIR = ROOT / "infra" / "charts" / "openrag-stack"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")
pytestmark = pytest.mark.skipif(HELM is None, reason="Helm is not installed")

TEMPLATES = ("_helpers.tpl", "configmap-env.yaml", "openrag.yaml", "raycluster.yaml", "pvc.yaml")
RAY_CLUSTER = {
    "ray": {"enabled": True},
    "env": {"config": {"RAY_ADDRESS": "ray://openrag-raycluster-head-svc:10001"}},
}
S3 = {"type": "s3", "s3": {"bucket": "openrag-uploads", "endpointUrl": "http://silo:9000"}}


def _chart(tmp_path: Path) -> Path:
    chart = tmp_path / "openrag-stack"
    templates = chart / "templates"
    templates.mkdir(parents=True, exist_ok=True)
    shutil.copy(CHART_DIR / "values.yaml", chart / "values.yaml")
    for name in TEMPLATES:
        shutil.copy(CHART_DIR / "templates" / name, templates / name)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: openrag-stack\nversion: 0.0.0\n", encoding="utf-8")
    return chart


def _merge(base: dict, extra: dict) -> dict:
    merged = dict(base)
    for key, value in extra.items():
        merged[key] = _merge(merged[key], value) if isinstance(value, dict) and key in merged else value
    return merged


def _helm(tmp_path: Path, *values: dict, args: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    # The queue's pods and the store: test_helm_indexing_workers.py.
    merged: dict = {"indexing": {"backend": "ray"}}
    for value in values:
        merged = _merge(merged, value)
    values_file = tmp_path / "override.yaml"
    values_file.write_text(yaml.safe_dump(merged), encoding="utf-8")
    command = [HELM, "template", "test", str(_chart(tmp_path)), "-f", str(values_file), *args]
    return subprocess.run(command, check=False, capture_output=True, text=True)


def _notes(tmp_path: Path, *values: dict) -> str:
    """NOTES.txt as rendered: `helm template` never prints it, so it is rendered under a second name."""
    notes = (CHART_DIR / "templates" / "NOTES.txt").read_text(encoding="utf-8")
    chart = _chart(tmp_path)
    (chart / "templates" / "notes-under-test.yaml").write_text("notes: |\n" + indent(notes, "  "), encoding="utf-8")
    result = _helm(tmp_path, *values, args=("-s", "templates/notes-under-test.yaml"))
    assert result.returncode == 0, result.stderr
    return yaml.safe_load(result.stdout)["notes"]


def _render(tmp_path: Path, *values: dict) -> dict[tuple[str, str], dict]:
    result = _helm(tmp_path, *values)
    assert result.returncode == 0, result.stderr
    return {
        (document["kind"], document["metadata"]["name"]): document
        for document in yaml.safe_load_all(result.stdout)
        if document
    }


def _refused(tmp_path: Path, *values: dict) -> str:
    result = _helm(tmp_path, *values)
    assert result.returncode != 0, "the chart rendered"
    return result.stderr


def _env(documents) -> dict:
    return next(doc for (kind, name), doc in documents.items() if kind == "ConfigMap" and name.endswith("-env"))["data"]


def _pods(documents) -> dict[str, dict]:
    """The pod specs: the openrag Deployment's, and the Ray head's and worker group's."""
    pods = {}
    for (kind, _), document in documents.items():
        if kind == "Deployment":
            pods["openrag"] = document["spec"]["template"]["spec"]
        elif kind == "RayCluster":
            pods["ray-head"] = document["spec"]["headGroupSpec"]["template"]["spec"]
            pods["ray-worker"] = document["spec"]["workerGroupSpecs"][0]["template"]["spec"]
    return pods


def _mounts_data(pod: dict) -> bool:
    mounted = any(mount["name"] == "data" for mount in pod["containers"][0]["volumeMounts"])
    declared = any(volume["name"] == "data" for volume in pod["volumes"])
    assert mounted == declared, "a data volume declared and not mounted, or the reverse"
    return mounted


def _access_modes(documents) -> dict[str, list[str]]:
    return {
        name.removeprefix("openrag-"): document["spec"]["accessModes"]
        for (kind, name), document in documents.items()
        if kind == "PersistentVolumeClaim"
    }


def _env_names(pod: dict) -> list[str]:
    return [entry["name"] for entry in pod["containers"][0].get("env", [])]


# --- the store ---------------------------------------------------------------------


def test_the_default_is_the_filesystem_and_every_pod_mounts_the_data_volume(tmp_path):
    documents = _render(tmp_path, RAY_CLUSTER)

    env = _env(documents)
    assert env["UPLOAD_STORE"] == "fs"
    assert not [key for key in env if key.startswith("S3_")]
    pods = _pods(documents)
    assert set(pods) == {"openrag", "ray-head", "ray-worker"}
    assert all(_mounts_data(pod) for pod in pods.values())


def test_s3_renders_the_settings_the_app_reads(tmp_path, monkeypatch):
    store = _merge(S3, {"s3": {"region": "eu-west-3", "addressingStyle": "path", "presignDownloads": True}})
    env = _env(_render(tmp_path, {"uploadStore": store}))

    assert {key: value for key, value in env.items() if key == "UPLOAD_STORE" or key.startswith("S3_")} == {
        "UPLOAD_STORE": "s3",
        "S3_BUCKET": "openrag-uploads",
        "S3_ENDPOINT_URL": "http://silo:9000",
        "S3_REGION": "eu-west-3",
        "S3_ADDRESSING_STYLE": "path",
        "S3_PRESIGN_DOWNLOADS": "true",
    }
    for key, value in env.items():
        if key == "UPLOAD_STORE" or key.startswith("S3_"):
            monkeypatch.setenv(key, value)
    s3 = load_config().upload_store
    assert (s3.type, s3.s3.bucket, s3.s3.endpoint_url, s3.s3.region) == (
        "s3",
        "openrag-uploads",
        "http://silo:9000",
        "eu-west-3",
    )
    assert (s3.s3.addressing_style, s3.s3.presign_downloads) == ("path", True)


def test_with_s3_the_ray_pods_drop_the_data_volume_and_the_openrag_pods_keep_it(tmp_path):
    pods = _pods(_render(tmp_path, RAY_CLUSTER, {"uploadStore": S3}))

    assert _mounts_data(pods["openrag"])
    assert not _mounts_data(pods["ray-head"])
    assert not _mounts_data(pods["ray-worker"])
    # The other shared volumes stay.
    for pod in pods.values():
        assert {"model-weights", "venv"} <= {mount["name"] for mount in pod["containers"][0]["volumeMounts"]}


def test_the_openrag_pods_can_drop_the_data_volume_too(tmp_path):
    store = _merge(S3, {"s3": {"mountDataVolume": False}})
    documents = _render(tmp_path, RAY_CLUSTER, {"uploadStore": store})

    assert not any(_mounts_data(pod) for pod in _pods(documents).values())
    # The claim stays: it holds the files a rollback serves.
    assert "data" in _access_modes(documents)


def test_mount_data_volume_means_nothing_with_the_filesystem(tmp_path):
    pods = _pods(_render(tmp_path, RAY_CLUSTER, {"uploadStore": {"s3": {"mountDataVolume": False}}}))

    assert all(_mounts_data(pod) for pod in pods.values())


def test_the_credentials_secret_reaches_the_openrag_and_ray_containers(tmp_path):
    store = _merge(
        S3, {"s3": {"existingSecret": "uploads-s3", "accessKeyIdKey": "accesskey", "secretAccessKeyKey": "secretkey"}}
    )
    pods = _pods(_render(tmp_path, RAY_CLUSTER, {"uploadStore": store}))

    for name, pod in pods.items():
        env = {entry["name"]: entry for entry in pod["containers"][0]["env"]}
        assert env["AWS_ACCESS_KEY_ID"]["valueFrom"]["secretKeyRef"] == {"name": "uploads-s3", "key": "accesskey"}, name
        assert env["AWS_SECRET_ACCESS_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "uploads-s3", "key": "secretkey"}


def test_without_a_credentials_secret_the_pods_get_no_credential_entries(tmp_path):
    pods = _pods(_render(tmp_path, RAY_CLUSTER, {"uploadStore": _merge(S3, {"s3": {"existingSecret": "unused"}})}))
    assert all("AWS_ACCESS_KEY_ID" in _env_names(pod) for pod in pods.values())

    pods = _pods(_render(tmp_path, RAY_CLUSTER, {"uploadStore": S3}))
    assert not any("AWS_ACCESS_KEY_ID" in _env_names(pod) for pod in pods.values())
    # With the filesystem and no bucket, a Secret named for S3 is not read.
    fs = {"uploadStore": {"s3": {"existingSecret": "uploads-s3"}}}
    assert not any("AWS_ACCESS_KEY_ID" in _env_names(pod) for pod in _pods(_render(tmp_path, RAY_CLUSTER, fs)).values())


def test_before_the_switch_the_pods_get_the_bucket_and_keep_the_filesystem(tmp_path, monkeypatch):
    """With fs and a bucket, the migration script can run in an openrag pod as it is."""
    store = {"type": "fs", "s3": {**S3["s3"], "existingSecret": "uploads-s3"}}
    documents = _render(tmp_path, RAY_CLUSTER, {"uploadStore": store})

    env = _env(documents)
    assert (env["UPLOAD_STORE"], env["S3_BUCKET"], env["S3_ENDPOINT_URL"]) == (
        "fs",
        "openrag-uploads",
        "http://silo:9000",
    )
    pods = _pods(documents)
    assert all("AWS_SECRET_ACCESS_KEY" in _env_names(pod) for pod in pods.values())
    assert all(_mounts_data(pod) for pod in pods.values())
    for key, value in env.items():
        if key == "UPLOAD_STORE" or key.startswith("S3_"):
            monkeypatch.setenv(key, value)
    config = load_config().upload_store
    assert (config.type, config.s3.bucket) == ("fs", "openrag-uploads")


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"uploadStore": {"type": "minio"}}, "uploadStore.type"),
        ({"uploadStore": {"type": "s3"}}, "uploadStore.s3.bucket"),
        ({"uploadStore": _merge(S3, {"s3": {"addressingStyle": "dns"}})}, "addressingStyle"),
        ({"uploadStore": {"s3": {"bucket": "b", "addressingStyle": "dns"}}}, "addressingStyle"),
        ({"env": {"config": {"UPLOAD_STORE": "s3"}}}, "env.config sets UPLOAD_STORE"),
        ({"env": {"config": {"S3_BUCKET": "other"}}}, "env.config sets S3_BUCKET"),
        ({"env": {"secrets": {"S3_ENDPOINT_URL": "http://other"}}}, "env.secrets sets S3_ENDPOINT_URL"),
        ({"openrag": {"extraEnv": [{"name": "UPLOAD_STORE", "value": "fs"}]}}, "openrag.extraEnv sets UPLOAD_STORE"),
        (
            {"uploadStore": S3, "env": {"config": {"AWS_SECRET_ACCESS_KEY": "in-a-configmap"}}},
            "env.config sets AWS_SECRET_ACCESS_KEY",
        ),
        (
            {
                "uploadStore": _merge(S3, {"s3": {"existingSecret": "uploads-s3"}}),
                "env": {"secrets": {"AWS_ACCESS_KEY_ID": "x"}},
            },
            "env.secrets sets AWS_ACCESS_KEY_ID",
        ),
        (
            {
                "uploadStore": _merge(S3, {"s3": {"existingSecret": "uploads-s3"}}),
                "openrag": {"extraEnv": [{"name": "AWS_SECRET_ACCESS_KEY", "value": "x"}]},
            },
            "openrag.extraEnv sets AWS_SECRET_ACCESS_KEY",
        ),
        (
            # Only the openrag pods get extraEnv: the Ray workers would have no credentials.
            _merge(
                RAY_CLUSTER,
                {"uploadStore": S3, "openrag": {"extraEnv": [{"name": "AWS_ACCESS_KEY_ID", "value": "x"}]}},
            ),
            "openrag.extraEnv sets AWS_ACCESS_KEY_ID, which the Ray pods don't get",
        ),
    ],
)
def test_settings_the_pods_would_not_run_with_are_refused(tmp_path, values, message):
    assert message in _refused(tmp_path, values)


def test_with_the_embedded_ray_the_key_pair_can_come_from_extra_env(tmp_path):
    # The one openrag pod does everything.
    pair = [{"name": name, "value": "x"} for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")]
    pods = _pods(_render(tmp_path, {"uploadStore": S3, "openrag": {"extraEnv": pair}}))
    assert {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"} <= set(_env_names(pods["openrag"]))


def test_the_install_notes_point_at_the_migration_with_s3(tmp_path):
    assert "migrate_uploads_to_s3.py" in _notes(tmp_path, {"uploadStore": S3})
    assert "migrate_uploads_to_s3.py" not in _notes(tmp_path)


# --- access modes ------------------------------------------------------------------


def test_persistence_access_mode_still_sets_all_three_volumes(tmp_path):
    assert _access_modes(_render(tmp_path)) == {
        "model-weights": ["ReadWriteMany"],
        "data": ["ReadWriteMany"],
        "venv": ["ReadWriteMany"],
    }
    assert _access_modes(_render(tmp_path, {"persistence": {"accessMode": "ReadWriteOnce"}})) == {
        "model-weights": ["ReadWriteOnce"],
        "data": ["ReadWriteOnce"],
        "venv": ["ReadWriteOnce"],
    }


def test_a_volume_sets_its_own_access_mode(tmp_path):
    values = {"persistence": {"volumes": {"data": {"size": "20Gi", "accessMode": "ReadWriteOnce"}}}}
    documents = _render(tmp_path, values)

    assert _access_modes(documents) == {
        "model-weights": ["ReadWriteMany"],
        "data": ["ReadWriteOnce"],
        "venv": ["ReadWriteMany"],
    }
    data = documents[("PersistentVolumeClaim", "openrag-data")]
    assert data["spec"]["resources"]["requests"]["storage"] == "20Gi"


def _strategy(documents) -> dict | None:
    return documents[("Deployment", "openrag-openrag")]["spec"].get("strategy")


@pytest.mark.parametrize("mode", ["ReadWriteOnce", "ReadWriteOncePod"])
def test_a_data_volume_one_node_mounts_is_released_before_the_new_pod_starts(tmp_path, mode):
    once = {"persistence": {"volumes": {"data": {"size": "20Gi", "accessMode": mode}}}}
    strategy = _strategy(_render(tmp_path, RAY_CLUSTER, once, {"uploadStore": S3}))
    assert strategy == {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1}}

    # Nothing to release: the volume is shared, or not mounted.
    assert _strategy(_render(tmp_path, RAY_CLUSTER, {"uploadStore": S3})) is None
    unmounted = {"uploadStore": _merge(S3, {"s3": {"mountDataVolume": False}})}
    assert _strategy(_render(tmp_path, RAY_CLUSTER, once, unmounted)) is None
    # The embedded Ray already stops the old pod first.
    assert _strategy(_render(tmp_path, once, {"uploadStore": S3})) == {"type": "Recreate"}


@pytest.mark.parametrize("mode", ["ReadWriteOnce", "ReadWriteOncePod"])
def test_several_replicas_cannot_share_a_data_volume_one_node_mounts(tmp_path, mode):
    values = {
        "openrag": {"replicas": 2},
        "uploadStore": S3,
        "persistence": {"volumes": {"data": {"size": "20Gi", "accessMode": mode}}},
    }
    refusal = _refused(tmp_path, RAY_CLUSTER, values)
    assert "openrag.replicas is 2" in refusal and mode in refusal

    # The ways out it names.
    unmounted = {"uploadStore": _merge(S3, {"s3": {"mountDataVolume": False}})}
    shared = {"persistence": {"volumes": {"data": {"accessMode": "ReadWriteMany"}}}}
    for change in (unmounted, shared, {"openrag": {"replicas": 1}}):
        _render(tmp_path, RAY_CLUSTER, values, change)


@pytest.mark.parametrize("mode", ["RWX", "ReadOnlyMany"])
def test_an_access_mode_the_pods_cannot_run_with_is_refused(tmp_path, mode):
    values = {"persistence": {"volumes": {"venv": {"size": "20Gi", "accessMode": mode}}}}
    assert "persistence.volumes.venv.accessMode" in _refused(tmp_path, values)
