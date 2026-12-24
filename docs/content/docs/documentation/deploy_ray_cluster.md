---
title: Ray Cluster
---

# ⚡ Distributed Deployment in a Ray Cluster

This guide explains how to deploy **OpenRAG** across multiple machines using **Ray** for distributed indexing and processing. Since UNRELEASED, indexing runs without Ray by default, so it needs `INDEXING_BACKEND=ray`.

---

## ✅ 1. Set Environment Variables

Ensure your `.env` file includes the standard app variables **plus Ray-specific ones** listed below:
The Ray container gets these values directly from Docker's `--env-file /ray_mount/.env`
in `infra/cluster.yaml`; keep that file available at the same path on the Docker hosts.
No `SHARED_ENV` variable is needed. When starting the Compose app, use that same file
for Compose interpolation and the API/preflight env file so database and storage
credentials match across services.

```bash 
// .env
# Ray
INDEXING_BACKEND=ray
# Resources for all files
RAY_POOL_SIZE=1
RAY_MAX_TASKS_PER_WORKER=5

# PDF specific resources when using marker
MARKER_MAX_TASKS_PER_CHILD=10
MARKER_MAX_PROCESSES=5 # Number of subprocesses <-> Number of concurrent pdfs per worker
MARKER_POOL_SIZE=1 # Number of workers (typically 1 worker per cluster node)
MARKER_NUM_GPUS=0.6

RAY_DASHBOARD_PORT=8265
RAY_ADDRESS=ray://X.X.X.X:10001
HEAD_NODE_IP=X.X.X.X
RAY_HEAD_ADDRESS=X.X.X.X:6379
# RAY_ENABLE_RECORD_ACTOR_TASK_LOGGING=1 # to enable logs at task level in ray dashboard
RAY_task_retry_delay_ms=3000

# Ray volumes
DATA_VOLUME=/ray_mount/data
MODEL_WEIGHTS_VOLUME=/ray_mount/model_weights
CONFIG_VOLUME=/ray_mount/.hydra_config
UV_LINK_MODE=copy
UV_CACHE_DIR=/tmp/uv-cache 
```

✅ Use host IPs instead of Docker service names :

```diff lang="bash"
// .env
- EMBEDDER_BASE_URL=http://vllm:8000/v1
+ EMBEDDER_BASE_URL=http://<HOST-IP>:8000/v1  # ✅ instead of http://vllm:8000/v1

- VDB_HOST=milvus
+ VDB_HOST=<HOST-IP>                          # ✅ instead of VDB_HOST=milvus
```

:::tip[**Tips**]
- `RAY_POOL_SIZE` defines the number of indexer worker actors created to handle indexation tasks, and `RAY_MAX_TASKS_PER_WORKER` the number of files each worker processes concurrently.  
Total indexing concurrency is `RAY_POOL_SIZE × RAY_MAX_TASKS_PER_WORKER` — e.g. `RAY_POOL_SIZE=8` with `RAY_MAX_TASKS_PER_WORKER=5` allows up to **40 concurrent indexation tasks**. Size these to your cluster capacity.
:::

:::caution
`RAY_POOL_SIZE` and `RAY_MAX_TASKS_PER_WORKER` size **indexing throughput**, not GPU reservation — the indexer workers don't claim GPU memory. GPU on each node is consumed by the model servers (e.g. vLLM) and by the GPU-accelerated parsers, so budget GPU memory through **`MARKER_NUM_GPUS`** / **`MARKER_POOL_SIZE`** (and the Docling equivalents) and the model-server settings rather than through the indexer pool size.
:::

---

## 📁 2. Set Up Shared Storage

All nodes need to access shared configuration and data folders.  
We recommend using **GlusterFS** for this.

➡ Follow the [GlusterFS Setup Guide](/openrag/documentation/setup_glusterfs/) to configure:

- Shared access to:
  - `.env`
  - `.hydra_config`
  - `/data` (uploaded files)
  - `/model_weights` (embedding model cache)

---

## 🚀 3. Start the Ray Cluster

First, prepare your `cluster.yaml` file (a ready-to-edit example ships at `infra/cluster.yaml`). Here's an example for a **local provider**:

```yaml
// cluster.yaml
cluster_name: rag-cluster
provider:
  type: local
  head_ip: 10.0.0.1
  worker_ips: [10.0.0.2]  # Static IPs of other nodes (does not auto-start workers)

docker:
  image: ghcr.io/linagora/openrag-ray
  pull_before_run: true
  container_name: ray_node
  run_options:
    - --gpus all
    - -v /ray_mount/model_weights:/app/model_weights
    - -v /ray_mount/data:/app/data
    - -v /ray_mount/.hydra_config:/app/.hydra_config
    - --env-file /ray_mount/.env

auth:
  ssh_user: ubuntu
  ssh_private_key: path/to/private/key # Replace with your actual ssh key path

head_start_ray_commands:
    - uv run ray stop
    - uv run ray start --head --dashboard-host ${RAY_DASHBOARD_HOST:-127.0.0.1} --dashboard-port ${RAY_DASHBOARD_PORT:-8265} --node-ip-address ${HEAD_NODE_IP} --autoscaling-config=~/ray_bootstrap_config.yaml
worker_start_ray_commands:
    - uv run ray stop
    - uv run ray start --address ${HEAD_NODE_IP:-10.0.0.1}:6379
```

> 🛠️ The base image (`ghcr.io/linagora/openrag-ray`) must be built from the repository root with `infra/docker/ray.Dockerfile` and pushed to a container registry before use.

### ⬆️ Launch the cluster

```bash
uv run ray up -y cluster.yaml
```

## 🐳 4. Launch the OpenRAG App

Use the Docker Compose setup:

```bash
OPENRAG_ENV_FILE=/ray_mount/.env docker compose --env-file /ray_mount/.env up -d
```

Once running, **OpenRAG will auto-connect** to the Ray cluster using `RAY_ADDRESS` from `.env`.

:::note
When `RAY_ADDRESS` is set, the app **attaches** to the external cluster and does **not** start its own embedded Ray dashboard — the head node owns it. Keep the dashboard bound to `127.0.0.1` by default because the dashboard API is unauthenticated ([CVE-2023-48022](https://nvd.nist.gov/vuln/detail/CVE-2023-48022)). If operators need remote dashboard access, expose it only through a private network, SSH tunnel, or authenticated proxy.
:::

### Retire an old indexer actor generation

Detached indexer actors survive an API-only rollout when OpenRAG uses an external Ray cluster. When an upgrade changes the indexer actor protocol, stop traffic to API replicas using the old generation, then retire that generation from a checkout of the new release.

The first transition is from the original unversioned actors to `v2`. Those actors cannot report whether they are idle, so verify that the old API replicas and indexing jobs have stopped before confirming their removal:

```bash
PYTHONPATH=openrag uv run python -m services.workers.retire_indexer_generation \
  --ray-address "${RAY_ADDRESS}" \
  --generation legacy \
  --confirm-legacy-idle
```

Protocol-aware generations drain automatically. For example, a future `v2` retirement rejects new submissions, waits for all accepted jobs to settle, and only then removes the dispatcher and workers:

```bash
PYTHONPATH=openrag uv run python -m services.workers.retire_indexer_generation \
  --ray-address "${RAY_ADDRESS}" \
  --generation v2 \
  --timeout 3600
```

If the timeout expires, the command leaves the actors running. Do not use the legacy confirmation while old API replicas can still submit indexing work. A complete Ray cluster restart also removes all detached generations.

After jobs settle, stage-history writer shutdown has a separate deadline. If a writer does not respond, the command logs the affected worker and continues removing the idle generation; its remaining history may be incomplete.

:::caution
Some upgrades also replace the shared `TaskStateManager` actor: the first replica of the new release kills it at startup when it lacks a method the new release needs, and creates a new one. 2.3.x (`v13`) does this to a 2.2.x deployment (`v7`). Old-generation workers keep a handle to the killed actor, so the jobs they are still running lose their state writes, and their tasks stay `SERIALIZING` in the status API. For such an upgrade, drain the old generation before the first new replica starts: stop traffic to the old replicas, run the retirement command above for the old generation (it waits for accepted jobs to settle), then start the new release.
:::

---

With this setup, your app is now fully distributed and ready to handle concurrent tasks across your Ray cluster.


## 🛠️ Troubleshooting

### ❌ Permission Denied Errors

If you encounter errors like `Permission denied` when Ray or Docker tries to access shared folders (SQL database, model files, ...), it's likely due to insufficient permissions on the host system.

👉 To resolve this, you can set full read/write/execute permissions on the shared directory:

```bash
sudo chmod -R 777 /ray_mount
```
