---
title: Upgrading OpenRAG
tableOfContents:
  maxHeadingLevel: 4
---

Each upgrade has a section for what changes in every deployment, followed by the
procedure for Kubernetes and for Docker Compose. Read all of it for the version you
are moving to before you start. The 2.3.0 instructions assume you run 2.2.1 or
2.2.2; on an earlier release, upgrade to 2.2.2 first.

The commands are written for bash. In zsh, run `setopt interactive_comments sh_word_split`
first. Without it, zsh does not treat `#` as the start of a comment and does not
split `$DC` into `docker compose`, so the commands below fail.

## OpenRAG UNRELEASED on Kubernetes: Ray Serve needs `RAY_ADDRESS`

With `ray.enabled: true` and `ENABLE_RAY_SERVE=true`, the API only deploys Ray
Serve on the chart's `RayCluster` when `RAY_ADDRESS` points at it. Without
`RAY_ADDRESS` it starts its own Ray inside the OpenRAG pod and runs Serve there.
Nothing then listens on the Ray head's `ray-serve` port, which the probes and
the Ingress target: the startup probe restarts the pod over and over, and the
Ingress serves no API. Earlier charts rendered that combination, and
`values-linagora.yaml` used it.

From OpenRAG UNRELEASED, the chart refuses `ray.enabled: true` unless
`RAY_ADDRESS` is this release's head Service as a Ray Client address,
`ray://<fullname>-raycluster-head-svc:10001` (the host optionally followed by
`.<namespace>`, `.<namespace>.svc` or the full cluster domain), with or without
Ray Serve. No address, another cluster (`auto` included), an IP (even the
head's), `RAY://`, no `ray://`, another port or no port are refused: the `RayCluster` would do no work, or the API would fail to connect.
`values-linagora.yaml` now sets `RAY_ADDRESS` to this release's head Service and
turns Ray Serve off: the API runs under uvicorn in
the OpenRAG pods and sends indexing to the `RayCluster`. With your own values, set
`RAY_ADDRESS` before the upgrade; for an external cluster, set `ray.enabled: false`
instead. The render error prints the exact address:

```yaml
env:
  config:
    RAY_ADDRESS: 'ray://{{ include "openrag-stack.fullname" . }}-raycluster-head-svc:10001'
```

Put it in `env.config` even when an `env.existingSecret` already carries it: the
chart cannot read that Secret, and the Secret's copy still wins at runtime. So
that Secret, or what a secrets provider writes, must agree with what the chart
checks: before the upgrade, remove `RAY_ADDRESS`, `ENABLE_RAY_SERVE` and
`RAY_SERVE_PORT` from it, or give them the values you set in `env.config`. An
older external `RAY_ADDRESS` or an `ENABLE_RAY_SERVE=true` left there would
override them: the API would join that cluster, or start Ray Serve under the
uvicorn probes.

With `values-linagora.yaml`, indexing then moves from the OpenRAG pod, where the
earlier overlay's embedded Ray ran it, to the Ray pods. They read `env.config` and
the env Secret, but not `openrag.extraEnv`, `openrag.extraVolumes` or
`openrag.extraVolumeMounts`, and the chart has no such values for them. Before the
upgrade, move what indexing needs from those: a credential to the env Secret
(`env.secrets`, or the Secret you provide through `env.existingSecret` or a
secrets provider), another setting to `env.config`. A key in the Secret wins over
`env.config`. The chart's own Secret sets its API keys, `VLM_API_KEY` among them,
to empty values by default, so a credential moved to `env.config` would reach the
pods empty. A Secret you provide must not carry a setting you move to
`env.config`, unless it holds the same value. A file, a CA
certificate for example, has to be in the Ray image.

If the OpenRAG pod's `init-venv` still waits once the Ray pods run, the volume
held an environment built for another Python, which the Ray head replaced:
[recreate the Ray pods](#openrag-235-on-kubernetes-recreate-the-ray-pods). The
new head rebuilds the environment.

The reverse is refused too: `ray.enabled: false` with a `RAY_ADDRESS` naming this
release's own head Service (`values-linagora.yaml` with `ray.enabled: false` on
top, say), which the chart then doesn't render. Set `ray.enabled: true`, or set
`env.config.RAY_ADDRESS: ""` to run the embedded Ray, or point it at a cluster you
run yourself. Not `null`: Helm keeps a `null` for a key the chart doesn't define,
and the chart refuses one in `env.config` or `env.secrets`, which would reach the
pods as the string `<nil>`.

The Ray pods read the same ConfigMap, but this `RAY_ADDRESS` doesn't reach their
Ray: KubeRay sets its own on the Ray containers, which wins over the ConfigMap's.
They do need recreating in the upgrade, though: KubeRay doesn't recreate Ray
pods when the chart changes, so they would keep the previous release's image
and configuration, and the new API attaches to them. With the previous
`values-linagora.yaml` they did no work, and may run an older image still. The
steps below recreate them while OpenRAG is down. Under Ray Serve, the upgrade also opens the
head's `ray-serve` port to the Ingress controller when `networkPolicy.enabled` (the
default) and `openrag.ingress.enabled` are on: before, the default-deny policy
admitted only port 8080 from outside the namespace, so an Ingress controller in
another namespace got no answer. It opens to any source unless you list the
controller in `networkPolicy.rayServe.from`; `networkPolicy.rayServe.enabled: false`
leaves it closed.

If you had already set `RAY_ADDRESS` (in an `env.existingSecret`, say) and ran
Ray Serve on the `RayCluster`, and this upgrade turns Ray Serve off (with
`values-linagora.yaml`, for one), the previous release's API runs on the Ray head
as the Ray Serve application `default`. Until the Ray pods are recreated it would
go on serving with the previous release and its configuration, beside the new
API, and each of its replicas holds a CPU of the cluster (Ray Serve's default),
which indexing then lacks. Step 2 stops it before `helm upgrade`, not after.

With `ray.enabled: true`:

`NS`, `RELEASE`, `FULLNAME` and `VALUES` are as in
[2.2.x to 2.3.0 on Kubernetes](#22x-to-230-on-kubernetes), and `CHART_VERSION`
is this release's chart version.

1. Set `openrag.replicas` in your values to the capacity you need. The API ran
   as `RAY_SERVE_NUM_REPLICAS` Serve replicas (`4` by default); under uvicorn it
   runs one process per OpenRAG pod, and each pod takes `openrag.resources`, a
   GPU included by default. Then check that this release's chart renders your
   values, before the API stops. It now refuses:

   - `ray.enabled: true` with a `RAY_ADDRESS` other than this release's head
     as `ray://<fullname>-raycluster-head-svc:10001`: missing, another cluster
     (`auto` included), or a form Ray Client can't use. For an external
     cluster, set `ray.enabled: false`;
   - a `null` in `env.config`, or in `env.secrets` when the chart renders that
     Secret, for a key the chart's `values.yaml` doesn't define;
   - a `RAY_ADDRESS` with surrounding whitespace;
   - under Ray Serve, a `RAY_SERVE_PORT` other than `80`, the port the chart
     probes;
   - an `ENABLE_RAY_SERVE` other than `true` or `false` (`false` in any case,
     `0`, `no` and a blank also read as off). The container starts Ray Serve
     only on exactly `true`, so a `True`, `1` or `yes` used to run uvicorn while
     the app read Ray Serve as on: set `false` to keep uvicorn, `true` for Ray
     Serve.

   The chart reads `RAY_ADDRESS`, `ENABLE_RAY_SERVE` and `RAY_SERVE_PORT` from
   `env.secrets` too when it renders that Secret, and refuses them in
   `openrag.extraEnv`. Pass every `--set` you deploy with:

   ```bash
   helm upgrade "$RELEASE" oci://ghcr.io/linagora/openrag-stack --version "$CHART_VERSION" -n "$NS" -f "$VALUES" --dry-run > /dev/null
   ```

   Then stop traffic and wait until no indexing task is active, as in
   [where uploaded files are stored](#openrag-238-where-uploaded-files-are-stored).
2. Scale OpenRAG to zero, so that no pod of the previous release deploys the
   application again or holds a connection to the Ray head, and wait for its pods
   to be gone (if `kubectl wait` reports no matching resources, they already are):

   ```bash
   kubectl scale -n "$NS" deploy/"$FULLNAME-openrag" --replicas=0
   kubectl wait -n "$NS" pod -l app.kubernetes.io/name=openrag,app.kubernetes.io/instance="$FULLNAME" --for=delete --timeout=10m
   ```

   If you ran Ray Serve on the `RayCluster`, delete the application and wait
   until it is gone: `serve shutdown` only sends the request. The loop prints
   `deleted` within 10 minutes; if it doesn't, run the `serve status` command by
   hand and go on only once it says the application does not exist.

   ```bash
   HEAD_POD=$(kubectl get pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster",ray.io/node-type=head -o name)
   kubectl exec -n "$NS" "$HEAD_POD" -- /app/.venv/bin/serve shutdown -a http://localhost:8265 -y
   for _ in $(seq 120); do kubectl exec -n "$NS" "$HEAD_POD" -- /app/.venv/bin/serve status -a http://localhost:8265 -n default 2>&1 | grep -q 'does not exist' && echo deleted && break; sleep 5; done
   ```

3. Run `helm upgrade` with the same values and flags, without `--dry-run`, and
   with `--set openrag.replicas=0` last, so OpenRAG stays down while the Ray pods
   are replaced. Then delete every Ray pod, head included (`kubectl delete` waits
   until they are gone), and wait for KubeRay to create the head and every
   worker of the new release (up to 10 minutes), then for them to be Ready (up
   to 10 more). If
   it prints that a Ray pod is missing or not Ready, find out which with
   `kubectl get pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster"`, and go on
   only once every one is Ready:

   ```bash
   kubectl delete pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster"
   WANT=$(kubectl get raycluster -n "$NS" "$FULLNAME-raycluster" -o jsonpath='{.status.desiredWorkerReplicas}') && WANT=$((1 + ${WANT:-0})) || WANT=
   HAVE=0; [ -n "$WANT" ] && for _ in $(seq 120); do HAVE=$(kubectl get pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster" -o name | wc -l); [ "$HAVE" -ge "$WANT" ] && break; sleep 5; done
   [ -n "$WANT" ] && [ "$HAVE" -ge "$WANT" ] && kubectl wait -n "$NS" pod -l ray.io/cluster="$FULLNAME-raycluster" --for=condition=Ready --timeout=10m || echo "The RayCluster could not be read, or a Ray pod is missing or not Ready: find out with kubectl get raycluster and kubectl get pod before going on."
   ```

4. Run `helm upgrade` again with the same values and flags, without
   `--set openrag.replicas=0`: it sets `openrag.replicas` back from your values.
   Resume indexing once `kubectl rollout status -n "$NS" deploy/"$FULLNAME-openrag"`
   returns.

## OpenRAG 2.3.8: a replace keeps the file's metadata

Replacing a file (`PUT /indexer/partition/{partition}/file/{file_id}`) now keeps the
metadata the previous version had: `created_at`, `title`, `relationship_id`,
`parent_id` and any custom key. Keys the request sends replace those values; until now,
a key left out was dropped. What described the previous bytes is not kept: the file
name, size and content hash come from the new file, and `mimetype`, `language` and
`source_url` only if the request sends them.

A client that relied on a replace to drop a key now keeps it. To change a kept value,
send the key again in the replace's `metadata`; this includes
`relationship_id` and `parent_id`, which a replace without them no longer clears.

## OpenRAG 2.3.8: Marker memory on large PDFs

Marker no longer extracts the images of a PDF whose partition does not caption
them: they were rendered, copied between processes and held until the file's
last chunk, then dropped unread. The images it does extract leave the Marker
child PNG-encoded instead of decoded; one that cannot be encoded leaves decoded,
as before. A chunk of pages whose largest page would render above
`MARKER_MAX_PAGE_MEGAPIXELS` is rendered at a lower dpi, all its pages alike. At
the default of 16, a chunk whose pages are all A2 or smaller is untouched. See
`env_vars.md`.

A PDF now keeps at most `MARKER_MAX_IMAGE_MB_PER_DOCUMENT` of images for
captioning, 512 MiB by default. A PDF with more, whose images were all captioned
until now when memory held, loses the captions of the page ranges past it and is
marked degraded at `caption`; its text is indexed in full. Set it to `0` to keep
every image; the chart lists it, commented out, beside `MARKER_MAX_PAGE_MEGAPIXELS`.

This release moves the indexer actors to a new generation, `v27`: the pipeline
now tells the parser whether to extract images, which an older worker never does,
workers read uploads from the store `UPLOAD_STORE` picks, and they take the
metadata a callback echoes, which an older worker refuses.
With Ray inside the OpenRAG pod or container, the default, the upgrade restarts
Ray and the indexer workers and the parser pools are replaced, so nothing more
is needed. On a shared Ray cluster (`ray.enabled:
true`, or an external cluster), the previous release's indexer workers keep
running: stop traffic and wait until no indexing task is active before the
first replica of this release starts, as in
[Upgrades that change the indexer generation](/openrag/documentation/kubernetes/#upgrades-that-change-the-indexer-generation).
On an external cluster, retire the previous generation there (`v22` from 2.3.7,
`v23` to `v26` on a build of `develop`), as described in
[Retire an old indexer actor generation](/openrag/documentation/deploy_ray_cluster/#retire-an-old-indexer-actor-generation).

The `MarkerPool` actor is detached too, and is replaced by `MarkerPool-v2` in
this release (see [where uploaded files are stored](#openrag-238-where-uploaded-files-are-stored)):
the new pool extracts images only when needed. On an external Ray cluster, kill
the previous `MarkerPool` once no previous replica indexes. From a build of
`develop`, kill its `MarkerPool-v2` too: a pool from before
`MARKER_MAX_IMAGE_MB_PER_DOCUMENT` returns a conversion this release's indexer
workers can't read, and every PDF fails until it is replaced.

## OpenRAG 2.3.8: PDFs over 2,000 pages

Every PDF parser now converts only the first 2,000 pages of a PDF and logs a warning
with the PDF's page count. Until now only Marker did: PyMuPDF (the default), Docling
and the OCR clients converted every page. A longer PDF indexed before the upgrade
keeps all its chunks until it is indexed again; replacing it then drops what comes
after page 2,000. To index such a PDF whole, split it into files of at most 2,000
pages. No setting changes the limit.

## OpenRAG 2.3.8: query expansion removed

Retrieval no longer expands a query. The `multiQuery` retriever had the LLM write
variants of each query and searched with all of them; the `hyde` retriever had it
write an answer to the query and searched with that. Both are removed: retrieval
searches each query once, as the `single` retriever of the seeded `default`
preset did, and a retrieval preset has no `type` any more. The query
contextualizer still rewrites the last message as a standalone query, and splits
a question into sub-queries when it covers independent parts (two periods, two
products), but it does not add rephrasings of the same question.

The upgrade deletes the retrieval presets named `multiquery` and `hyde`, edited
or not, unless a partition uses one; to keep an edited one, rename it before
upgrading. A partition on one keeps it: the preset no longer expands the query,
and keeps its other settings (candidate and result limits, similarity threshold,
reranker), which can differ from `default`'s. Moving the partition to `default`
gives it `default`'s settings as well, so its results can change by more than the
expansion: compare the two presets first, or rename this one to keep its settings
under a name that no longer suggests an expansion. The upgrade removes `type`,
`llm`, `hyde_prompt_name` and `multi_query_prompt_name` from the stored retrieval
presets. A downgrade restores neither these fields nor the deleted presets; a
request that still sends the fields has no effect. `GET /presets/options` no
longer returns `retrieval_types`. `RETRIEVER_TYPE` is no longer read: remove it.
The retrieval configuration fingerprint, in a retrieval trace and in a partition
snapshot, changes once, even for an unchanged preset: the removed fields no longer
go into it.
The `hyde` and `multi_query` prompts are no longer used; they can still be listed,
edited and deleted, but not created. See
[Pipeline Presets](/openrag/documentation/api/#-pipeline-presets).

## OpenRAG 2.3.8: the bundled PostgreSQL image

The Helm chart now pins the bundled PostgreSQL image to PostgreSQL 18.7.0 by
digest, instead of the bitnami sub-chart's `latest`
(see [Bundled PostgreSQL image](/openrag/documentation/kubernetes/#bundled-postgresql-image)).
The image reference changes, so the upgrade restarts the PostgreSQL pod, which
starts only if its data directory is PostgreSQL 18. A release installed from chart
0.4.0 or later with the default image has one, but an image override may have left
an older major. To check before upgrading:

```sh
kubectl exec -n <release namespace> <fullname>-postgresql-0 -- cat /bitnami/postgresql/data/PG_VERSION
```

The chart's digest takes precedence over any tag, so if your values already set
`postgresql.image` (check with `helm get values <release> -n <release namespace>`),
the upgrade replaces that image with 18.7.0. If `PG_VERSION` prints anything other
than `18`, set `postgresql.image.repository` and `tag` to an image of that major and
`postgresql.image.digest: ""`, or dump and restore into PostgreSQL 18. Docker
Compose is not affected.

## OpenRAG 2.3.8 on Kubernetes: `POSTGRES_AUTO_CREATE_DB` the chart refuses

From OpenRAG 2.3.8, the chart checks `POSTGRES_AUTO_CREATE_DB` as it checks
`POSTGRES_RUN_MIGRATIONS` (see
[OpenRAG 2.3.2 on Kubernetes: migration settings the chart refuses](#openrag-232-on-kubernetes-migration-settings-the-chart-refuses)).
Values that rendered before can now stop `helm upgrade`, before it changes anything
in the cluster; the error names the setting to change. Render the new chart with
your values first, as in [Render the new chart offline](#render-the-new-chart-offline),
to find out before the upgrade.

| The chart refuses | What to change |
|---|---|
| `POSTGRES_AUTO_CREATE_DB` in `env.config` or `env.secrets` that disagrees with `postgresProvisioning.autoCreateDatabase`. This includes `POSTGRES_AUTO_CREATE_DB: "false"` set for a managed PostgreSQL while `autoCreateDatabase` is left at its default, `true`. | Remove `POSTGRES_AUTO_CREATE_DB` and set `autoCreateDatabase`, which the chart turns into that variable. |
| `POSTGRES_AUTO_CREATE_DB` in `env.config` or `env.secrets` with a value the app rejects at startup: anything but `true`, `1`, `yes`, `false`, `0`, `no` (in any case), or blank. | The same. |
| `autoCreateDatabase` set to anything but `true`, `1`, `yes`, `false`, `0` or `no`. A value such as `on` used to render and stop the app at startup; a blank one used to render and leave database creation on. | Set it to `true` or `false`. |

As for `POSTGRES_RUN_MIGRATIONS`, the chart can check `env.secrets` only when it
renders the Secret itself: a `POSTGRES_AUTO_CREATE_DB` in an `env.existingSecret` or
in a secret from an external secrets operator replaces `autoCreateDatabase`
unchecked.

## OpenRAG 2.3.8: where uploaded files are stored

Uploads, `index_url` downloads and `extractText` files are stored under new
directories of `DATA_DIR`: `originals/<partition>/<file id>/<upload id>.<ext>`
for a file kept after indexing, `uploads/` with `SAVE_UPLOADED_FILES=false`, and
`tmp/` for a file read once. The partition and file id are base64-encoded and the
file name is an upload id: the name a user gave is in the catalog, and a download
from `/static` still offers it for "Save as". Files uploaded before stay where they
are and are served, copied and deleted as before.

Each file's catalog row now names its stored file by an `object_key`, the key it
is stored under. A database migration sets it for every row, from the path the row
records, resolving `DATA_DIR` from the configuration of the process that runs it:
run it with the API's `DATA_DIR`. A row whose path is outside `DATA_DIR` (an
earlier `DATA_DIR`, an `index_url` download in `/tmp`) gets none: as before,
`/static` answers `404` for it and its file is not deleted. An `object_key` a
client sent in a file's metadata before the upgrade is replaced or removed.

Stop every API and MCP server of the previous release, and let its indexing
finish, before the migration runs: they still let a client set `object_key`, and
its workers write it to the row of a file they are still indexing, which the new
release would then act on. Stop traffic and wait until no indexing task is active
(`GET /queue/tasks?task_status=active` returns no task). Docker Compose's `up`
stops the old container before the new one starts, and so does the chart with the
embedded Ray (its `Recreate` strategy).

On a shared Ray cluster (`ray.enabled: true`, or an external cluster set through
`RAY_ADDRESS`) this is required, and not enough: this release moves the indexer
to generation `v27`, so follow
[Upgrades that change the indexer generation](/openrag/documentation/kubernetes/#upgrades-that-change-the-indexer-generation).
The chart replaces OpenRAG pods one at a time, and with
`postgresProvisioning.migrationJob.enabled` the migration Job runs while the
previous release still serves: scale the OpenRAG Deployment to zero before
`helm upgrade`. That does not stop what the previous release runs on the Ray
cluster: its workers, and under Ray Serve its API, which keeps serving after the
OpenRAG pods are gone. Delete every Ray pod too, as in
[recreate the Ray pods](#openrag-235-on-kubernetes-recreate-the-ray-pods), and on
an external cluster retire the previous generation there, as described in
[Retire an old indexer actor generation](/openrag/documentation/deploy_ray_cluster/#retire-an-old-indexer-actor-generation).

The migration updates `files` in batches of 1,000 rows, each committed on its own,
so a row is locked only while its batch is written; then it builds an index on
`files` concurrently, so writes go on meanwhile.

Rolling back keeps working once the migration is downgraded: the downgrade
removes `object_key` from every row. A previous release that applies migrations at
startup refuses to start until then. One that doesn't
(`postgresProvisioning.runMigrationsInApp: false`) starts on the upgraded database
and lets clients set `object_key` again, and neither `helm rollback` nor its
migration Job (a `pre-upgrade` hook) runs the downgrade. Run it before rolling
back, once this release is stopped, from this release's image, down to the last
revision of the release you go back to, not only to `28e0fe341729-1`, the revision
before this migration: this release adds others, which the previous release
doesn't know either. Follow every step of
[Roll back from the OIDC UTC release](#roll-back-from-the-oidc-utc-release), OIDC or
not: it gives the commands, why this release must be stopped first, and how to
start the previous one.

Each new
file's row still names its path, and the previous release offers it for "Save as"
under its upload id.
Only spreadsheets lose their download again: their chunks name only the file
name, so the previous release's `/static` answers `404` for them, as it did before.
A new file the previous release deletes leaves its hidden `.<name>.meta` behind,
which `scripts/find_orphan_originals.py` doesn't list: its documentation says when
to delete those.

Do not create `originals`, `uploads`, `tmp` or `legacy` at the top of `DATA_DIR`.
`DATA_DIR` must be on a case-sensitive filesystem: partition names and file ids are
stored base64-encoded, and `aaa` and `aaG` encode to `YWFh` and `YWFH`.

A partition name or file id longer than 191 bytes is now refused with `400` at
upload, copy and `index_url`: it cannot be stored under its own directory. Such a
partition can still be created, but takes no upload, and a file already indexed
under such an id can be deleted but no longer replaced. To find them:

```sql
SELECT partition FROM partitions WHERE octet_length(partition) > 191;
SELECT partition_name, file_id FROM files WHERE octet_length(file_id) > 191;
```

A copy of a file gets its own original, so deleting either no longer takes the
other's. It takes as much space as its source's, and with the default
`FILE_FENCES=ray` neither is deleted with its file:
`scripts/find_orphan_originals.py --delete` removes those no file uses. It is made
from the source's original when the copy starts. A copy of a file uploaded with
`SAVE_UPLOADED_FILES=false`, whose upload is deleted once indexed, gets none, and
neither does one that starts while its source is being deleted: the copy names its
source's, as copies did before, and `/static` answers `404` for it once that is
gone.

`/static` serves the original the file's catalog row names, never the chunk's, so
it now serves spreadsheets too: their chunks name only the file name, and
`/static` answered `404` for them. A request for several byte ranges gets the
whole file instead of a multipart answer, which was sent cut short; a single
range, as media players send, is served as before. A download paused before the
upgrade and resumed with a date in `If-Range` (the `Last-Modified` the previous
release sent) starts over from the beginning once: the route sends no
`Last-Modified`, and resumes only on its ETag.

`scripts/find_orphan_originals.py` lists the files under the new directories too.
Its summary names the store it read (`store`) instead of `data_dir`.

The parser pools are named `MarkerPool-v2`, `DoclingPool-v2`, `WhisperPool-v2`
and `WhisperActor-v2`: they read an upload from the store by its key, on the
node they run on, and the previous release's pools can't. With `UPLOAD_STORE=s3`
they no longer need the uploads' volume; with `fs` they still read `DATA_DIR`,
so every node that runs them keeps it mounted. On Docker Compose, and wherever Ray starts with the API,
the old pools stop with it. On a shared Ray cluster that outlives the release,
kill the old `MarkerPool`, `DoclingPool`, `WhisperPool` and `WhisperActor`
actors once no previous replica indexes, or they keep their GPU memory.
From a node of the cluster:

```python
import ray

ray.init(address="auto", namespace="openrag")
for name in ("MarkerPool", "DoclingPool", "WhisperPool", "WhisperActor"):
    try:
        ray.kill(ray.get_actor(name))
    except ValueError:  # not running on this cluster
        pass
```

`POST /actors/{name}/restart` takes only the new names.

A chat source no longer carries a `file_url` when `/static` would answer `404`
for it: a file uploaded with `SAVE_UPLOADED_FILES=false`, before this release
too, whose upload is deleted once indexed, and a copy that names an original
which is gone. `chunk_url` is unchanged, and Chainlit shows the passage of such
a source, a PDF's included, instead of leaving it out.

### Moving uploaded files to a bucket

Optional: a deployment can stay on the filesystem. Uploaded files can now be kept
in a bucket of any S3-compatible store (`UPLOAD_STORE=s3`, see
[Upload Store](/openrag/documentation/env_vars/#upload-store)). A deployment that
already holds files copies them into the bucket before it switches, with
`scripts/migrate_uploads_to_s3.py`. It copies each catalog row's file under the key
the S3 store reads for that row: a file stored by this release keeps its key
(`originals/…`), a file stored directly under `DATA_DIR` before goes under
`legacy/<its path under DATA_DIR>`, and a `SAVE_MARKDOWN` copy goes along. Nothing
in the database changes. Files no row names are not copied.

1. Create the bucket, with the permissions and the lifecycle rules listed in
   [Upload Store](/openrag/documentation/env_vars/#upload-store). The script needs
   the same permissions as the API. Use a bucket kept for these files: the script
   takes an object already there under the same key, with the same size, for the
   file itself, without comparing the bytes.
2. Give the deployment the bucket's settings while it still uses the filesystem.
   On Docker Compose, set `UPLOAD_STORE=fs` in `.env` (and the `S3_*`,
   `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` of another store, if you don't
   use the stack's own SILO), then add the overlay:
   `docker compose -f docker-compose.yaml -f s3.docker-compose.yaml up -d`, with
   `--profile cpu` before `up` on a CPU deployment. On the stack's SILO it creates
   the bucket. On Kubernetes, set `uploadStore.s3`
   (`bucket`, `endpointUrl`, `existingSecret`, see
   [Uploaded files in a bucket](/openrag/documentation/kubernetes/#uploaded-files-in-a-bucket)),
   keep `uploadStore.type: fs`, and run `helm upgrade`.
3. Run the script with `--dry-run` in the API container, from its working
   directory:

   ```bash
   # Docker Compose, GPU
   docker compose -f docker-compose.yaml -f s3.docker-compose.yaml exec openrag \
     uv run --no-dev python /app/scripts/migrate_uploads_to_s3.py --dry-run
   # Docker Compose, CPU
   docker compose -f docker-compose.yaml -f s3.docker-compose.yaml --profile cpu exec openrag-cpu \
     uv run --no-dev python /app/scripts/migrate_uploads_to_s3.py --dry-run
   # Kubernetes
   kubectl exec -n <release namespace> deploy/<fullname>-openrag -- \
     uv run --no-dev python /app/scripts/migrate_uploads_to_s3.py --dry-run
   ```

   It reads the catalog, `DATA_DIR` and the bucket, writes nothing, and prints one
   JSON line per file it would copy (`would_copy`), one per row the bucket won't
   have an object for, then a summary. Those rows are `no_object` (`reason`:
   `outside_data_dir`, a path outside `DATA_DIR` such as an earlier `DATA_DIR` or an
   `index_url` download once under `/tmp`; `symlink_outside_data_dir`, a file under
   `DATA_DIR` reached through a symlink that leaves it; `invalid_object_key`;
   `no_source`) and `missing` (the row's file is no longer under `DATA_DIR`).
   `/static` already answers `404` for both, and keeps doing so. With
   `SAVE_UPLOADED_FILES=false`, uploads deleted once indexed are only counted, as
   `not_kept`. If you have set it back to `true` since, the files indexed before this
   release while it was `false` are listed as `missing`, which is expected.
4. Run it without `--dry-run` to copy. It can run while the API serves, and as
   often as needed: what is already in the bucket is skipped, so a run stopped
   midway is completed by the next. A `differs` line names a key the bucket holds
   with another size, and its row; the object is left as it is. Exit codes are 0
   when every row's file is in the bucket, except those the summary counts as
   `not_kept`, 1 when rows were listed, 2 when a file failed or the run stopped.
5. Stop traffic and wait until no indexing task is active:
   `GET /queue/tasks?task_status=active`, with an admin's token (another user sees
   only their own tasks), returns no task. Then run the script once more: it copies
   what was uploaded since the previous run. Don't switch while it exits 2: fix what
   its `error` lines report and run it again. On exit 1, check each `differs` line:
   after the switch the bucket's object is the one served.
6. Switch. On Docker Compose, remove `UPLOAD_STORE=fs` from `.env` and run the same
   `up -d`. On Kubernetes, set `uploadStore.type: s3` and run `helm upgrade`. With
   the embedded Ray (the default), the `openrag` pod restarts with the new
   setting. On a shared Ray cluster, the indexer workers and the parser pools
   keep the store they were created with, and the Ray pods the environment they
   started with: delete every Ray pod after the upgrade, as in
   [recreate the Ray pods](#openrag-235-on-kubernetes-recreate-the-ray-pods), and
   restart an external cluster with the new settings, then the OpenRAG pods
   attached to it.
   The Ray pods no longer mount the data volume; the `openrag` pods keep it until
   you set `uploadStore.s3.mountDataVolume: false`.
7. Remove the copies of files deleted before the switch. The script deletes nothing
   in the bucket, so a file deleted after a run had copied it is still there, with
   no row. Once the last copy is more than 24 hours old, run
   `scripts/find_orphan_originals.py` in the API container, as in step 3 without
   `--dry-run`: it lists them, and `--delete` removes them. See
   [Uploaded files no catalog row uses](/openrag/documentation/catalog_reconciliation/#uploaded-files-no-catalog-row-uses)
   for the cases where it refuses.

Back up the bucket with the store's own tools (versioning, replication,
`mc mirror`).

To roll back, stop traffic and indexing as in step 5, set `UPLOAD_STORE=fs` again
(`UPLOAD_STORE=fs` in `.env`, or `uploadStore.type: fs` with
`uploadStore.s3.mountDataVolume: true`), and restart as in step 6, Ray pods
included. The files under `DATA_DIR` are served again. Files uploaded while the
bucket was used are only there: copy `originals/` back under
`DATA_DIR/originals/` first, where their keys name them (for example
`mc mirror <alias>/<bucket>/originals <DATA_DIR>/originals`). Files deleted while
the bucket was used are still under `DATA_DIR`:
`scripts/find_orphan_originals.py --delete` removes them, once they are more than
24 hours old. It deletes nothing when no file under `DATA_DIR` is used any more:
see [Uploaded files no catalog row uses](/openrag/documentation/catalog_reconciliation/#uploaded-files-no-catalog-row-uses)
for that case.

## OpenRAG 2.3.8: a failed-auth lockout

A locked-out client address still has the credentials OpenRAG generates checked:
user tokens (`or-` plus 32 lowercase hex digits) and OIDC session tokens. A valid
one works even if it wasn't used recently from that address; until now, only one
validated in the last two failure windows did. An invalid one gets `429`. In OIDC
mode, a browser page with no credential, or with a generated one that failed, asks
for a login instead of answering `429`, so users behind the address can sign in again.

Credentials that failed together from an address, or a request with none, are no
longer checked or counted again within the window, lockout or not: a script retrying
a stale or mistyped token counts one failure per window, and with a limit above 1 can
no longer keep its address locked out on its own. Only the whole set is remembered: a
credential that failed, sent with a different one, is checked again and can count
again. This holds for a credential refused
for a passing reason too, such as an identity provider outage during a session
refresh: it isn't checked again until the window passes, unless the session couldn't
be revoked either: that one is checked again, and during the lockout no credential
after it is.

A hand-chosen `AUTH_TOKEN` still gets `429` during the lockout, as before, unless it
has the shape of a generated token or session, or a generated credential that comes
before it authenticates the request. A session value that failed before a generated
credential, in a request that credential authenticated, no longer keeps the
credentials after it from being checked, for as long as that credential is
remembered. A generated one is still checked first until the lockout's extra checks
are spent, and stops the request if it can't be settled; after that, it is passed over.
Failures of different credentials during a lockout now count too, up to five times
`RATE_LIMIT_AUTH_FAILURE` over a moving window: past that, only generated
credentials that authenticated from the address in the last two failure windows
keep working, as they did through any lockout until now, and any other gets `429`,
on pages too. The loopback address, which Chat's calls to the API share for every
user, gets fifty times the limit instead.

In OIDC mode, a page or a Chat page load whose credentials fail now counts the
failure, as an API route always did, and Chat page loads go through the lockout
like other pages.

Requests sent at once from an address no longer all find the window open: a
credential other than a generated one is checked by no more requests at a time than
there are failures left in the window when they start. The others wait, in order of
arrival, for one of those checks to finish or for a failure to leave the window, and
past 64 waiting are answered as during a lockout; a `429` then says `Retry-After: 1`.
An API request with a credential the lockout left unchecked now gets `429`, not `401`
or `403`, even if the window reopened while the others were checked.
A script that sends a hand-chosen `AUTH_TOKEN` on more requests at once than the
limit sees the extra ones wait for the first checks; a request whose credentials are
all generated doesn't wait.

The MCP server now counts failed authentication too, as the API does, under the same
`RATE_LIMIT_AUTH_FAILURE`, in a count of its own: until now it checked every Bearer
token it was sent. Past the limit of different tokens failing from an address, MCP
clients there get `429`, except those with a valid generated token. It keys the
count on the client address, so behind a proxy it reads `X-Forwarded-For` from the
addresses in `UVICORN_FORWARDED_ALLOW_IPS`, as the API does: an MCP server behind a
proxy outside loopback needs that set, or all its clients share one count.

Nothing to change on upgrade, except for an MCP server behind such a proxy.

## OpenRAG 2.3.8: an OIDC login refused when group sync fails

This concerns you only with OIDC group sync on. A sync step that takes access away
(lowering a role, removing a membership with `OIDC_GROUP_SYNC_PRUNE=true`, or reading
the memberships to know whether to) must now succeed. If it fails, the login answers
`503` (`OIDC group sync failed`, with the cause in the server log); until now the
session opened with the previous rights. The user can sign in again once the database
is reachable. See [OIDC](/openrag/documentation/oidc/).

Nothing to change on upgrade.

## OpenRAG 2.3.8: OIDC sessions outside UTC

This concerns you only with `AUTH_MODE=oidc`, and only if the API or PostgreSQL does
not run in UTC. The Compose stack and the chart run both in UTC unless you changed
it; a managed PostgreSQL may not. To check:

- in the API container, `date +'%Z %z'` prints `UTC +0000`;
- in the OpenRAG database, as the user OpenRAG connects with, `SHOW timezone;`
  returns `UTC` or `Etc/UTC`.

If both do, skip this section, except to roll back this release: its
[rollback](#roll-back-from-the-oidc-utc-release) applies to every deployment, OIDC or not.

`oidc_sessions` stores its dates without a time zone. The previous release wrote
them in the API's local time and compared them with the database's. This release
uses UTC for both. Each release therefore misreads the other's sessions by the
offset: they end early, or stay valid after their expiry. Never let the two
releases run side by side, and don't let one inherit the other's sessions: the new
release must not start until the table is empty.

The commands use the variables of
[2.2.x to 2.3.0 with Docker Compose](#22x-to-230-with-docker-compose) (`DC`, `SVC`,
`PG_USER`, `DB`) and of [2.2.x to 2.3.0 on Kubernetes](#22x-to-230-on-kubernetes)
(`NS`, `RELEASE`, `FULLNAME`, `VALUES`, `PG_POD`, `DB`), with
`CHART_VERSION` set to this release's chart version. To upgrade:

1. Stop traffic and wait until no indexing task is active, as in
   [where uploaded files are stored](#openrag-238-where-uploaded-files-are-stored).
   Then stop every API replica of the previous release, and keep the new one from
   starting. Stop a standalone MCP server (`openrag/api/mcp/server.py`) too, if
   you run one: it writes to the tables this release's migrations change.
   - **Docker Compose:** `$DC stop $SVC`. `up -d` alone would replace the container
     with no gap to empty the table in.
   - **Kubernetes:** scale the previous release to zero, and wait for its pods to
     be gone (if `kubectl wait` reports no matching resources, they already are):

     ```bash
     kubectl scale -n "$NS" deploy/"$FULLNAME-openrag" --replicas=0
     kubectl wait -n "$NS" pod -l app.kubernetes.io/name=openrag,app.kubernetes.io/instance="$FULLNAME" \
       --for=delete --timeout=10m
     ```

     Do this before `helm upgrade`: with `postgresProvisioning.migrationJob.enabled`,
     this release's migration Job is a `pre-upgrade` hook, so it runs before Helm
     touches the Deployment, and the previous release would still serve during
     the migrations (see
     [where uploaded files are stored](#openrag-238-where-uploaded-files-are-stored)).
     Under Ray Serve (`ENABLE_RAY_SERVE=true`) with the OpenRAG pods attached to
     the chart's Ray cluster (`RAY_ADDRESS` set to its head), the API runs on the
     Ray head as the application `default`, and keeps serving after the OpenRAG
     pods are gone. Delete it now, and wait until the second command prints
     `Application "default" does not exist.`:

     ```bash
     HEAD_POD=$(kubectl get pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster",ray.io/node-type=head -o name)
     kubectl exec -n "$NS" "$HEAD_POD" -- /app/.venv/bin/serve shutdown -a http://localhost:8265 -y
     kubectl exec -n "$NS" "$HEAD_POD" -- /app/.venv/bin/serve status -a http://localhost:8265 -n default
     ```

     Then upgrade to this release with your values file and every `--set` you
     deploy with, plus `--set openrag.replicas=0`:

     ```bash
     helm upgrade "$RELEASE" oci://ghcr.io/linagora/openrag-stack \
       --version "$CHART_VERSION" -n "$NS" -f "$VALUES" --set openrag.replicas=0
     ```

     Without that flag, `helm upgrade` starts the new pods before the table is
     emptied. Don't use `--reuse-values`: it keeps the previous chart's defaults.

     If the chart runs the Ray cluster (`ray.enabled: true`), delete every Ray pod
     too, head included, only now that `helm upgrade` has returned (deleted before,
     they come back on the previous template), and wait for the new ones to be Ready.
     Don't scale OpenRAG up: that is step 3.

     ```bash
     kubectl delete pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster"
     WANT=$(kubectl get raycluster -n "$NS" "$FULLNAME-raycluster" -o jsonpath='{.status.desiredWorkerReplicas}') && WANT=$((1 + ${WANT:-0})) || WANT=
     HAVE=0; [ -n "$WANT" ] && for _ in $(seq 120); do HAVE=$(kubectl get pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster" -o name | wc -l); [ "$HAVE" -ge "$WANT" ] && break; sleep 5; done
     [ -n "$WANT" ] && [ "$HAVE" -ge "$WANT" ] && kubectl wait -n "$NS" pod -l ray.io/cluster="$FULLNAME-raycluster" --for=condition=Ready --timeout=10m || echo "The RayCluster could not be read, or a Ray pod is missing or not Ready: find out with kubectl get raycluster and kubectl get pod before going on."
     ```

   - **`ENABLE_RAY_SERVE=true` on a Ray cluster you run yourself:** the API runs on
     that cluster, as the Ray Serve application `default`, and outlives the OpenRAG
     containers. Delete it once they are stopped: one that starts deploys it again.
     On a cluster that serves only OpenRAG, `serve shutdown -a http://<Ray head>:8265 -y`
     deletes every application there. On a cluster that serves others too, delete
     only OpenRAG's, from a machine with the cluster's Ray and Python versions:

     ```bash
     python -c 'import ray; from ray import serve; ray.init(address="ray://<Ray head>:10001"); serve.delete("default")'
     ```

     Then wait until `serve status -a http://<Ray head>:8265 -n default` prints
     `Application "default" does not exist.`: `serve shutdown` returns before the
     application is gone, and only logs an error when it can't reach the cluster.
2. Once no API replica of the previous release runs, empty the table in the OpenRAG
   database, as the user OpenRAG connects with:
   - **Docker Compose, with the bundled PostgreSQL (`rdb`):**
     `$DC exec rdb psql -U "$PG_USER" -d "$DB" -c "DELETE FROM oidc_sessions"`;
   - **Kubernetes, with the bundled PostgreSQL:** the `helm upgrade` of step 1
     restarts it (see
     [the bundled PostgreSQL image](#openrag-238-the-bundled-postgresql-image)),
     so wait until it is back first:

     ```bash
     kubectl rollout status -n "$NS" statefulset/"${PG_POD%-0}" --timeout=10m
     kubectl exec -n "$NS" "$PG_POD" -- env PGDATABASE="$DB" \
       sh -c 'PGPASSWORD="${POSTGRES_PASSWORD:-$(cat "$POSTGRES_PASSWORD_FILE")}" psql -h 127.0.0.1 -U "${POSTGRES_USER:-postgres}" -c "DELETE FROM oidc_sessions"'
     ```

     It signs in with the pod's own user and password, those of
     `postgresql.auth.username`, whatever its secret's key is called.

   - **any other PostgreSQL** (`POSTGRES_HOST` set to your own server, on Docker
     Compose as on Kubernetes): `DELETE FROM oidc_sessions;` in `psql`, on the
     database OpenRAG uses.
3. Start this release:
   - **Docker Compose:** from a checkout of this release, `$DC up -d`.
   - **Kubernetes:** the `helm upgrade` of step 1, with the same values file and
     `--set` flags, but without `--set openrag.replicas=0`:

     ```bash
     helm upgrade "$RELEASE" oci://ghcr.io/linagora/openrag-stack \
       --version "$CHART_VERSION" -n "$NS" -f "$VALUES"
     ```

     Helm keeps no flag from step 1: one you leave out falls back to the chart's
     default. With no values at all, or with `--reuse-values`, Helm keeps the
     previous revision's, `openrag.replicas=0` included. If
     `kubectl get deploy -n "$NS" "$FULLNAME-openrag"` still shows zero replicas
     afterwards, scale it back to your usual count.
   - **`ENABLE_RAY_SERVE=true`:** nothing more to do: the OpenRAG containers or pods
     deploy this release's API on the Ray cluster when they start.

   Start this release's MCP server too, if you run one.

   Everyone signs in again. API tokens are not affected.

### Roll back from the OIDC UTC release

These steps apply to every deployment, OIDC or not: the downgrade in step 2 is
what [where uploaded files are stored](#openrag-238-where-uploaded-files-are-stored)
requires. "Upgrade step" refers to the numbered list above. Nothing of either
release may serve until the table is empty, and the downgrade runs while nothing
serves:

1. Stop traffic and wait until no indexing task is active
   (`GET /queue/tasks?task_status=active`, with an admin token, returns no
   task): on a Ray cluster outside the OpenRAG pod or container
   (`ray.enabled: true`, or `RAY_ADDRESS`), this release's workers outlive its
   API, and one still indexing would write to the rows the downgrade rewrites.
   Then stop everything of this release that writes to the database:
   - **Docker Compose:** `$DC stop $SVC`, and with the indexing queue's worker
     (profile `queue`) `$DC --profile queue stop $SVC indexing-worker-cpu`, since it
     writes to tables the downgrade drops.
   - **Kubernetes:** the `kubectl scale` and `kubectl wait` of upgrade step 1,
     without its `helm upgrade`.
   - **Ray Serve:** delete the application, as in upgrade step 1.
   - **A standalone MCP server** of this release, if you run one: it writes to
     the tables the downgrade changes.
   - **The Ray cluster's OpenRAG actors**, with `ray.enabled: true` or an external
     cluster: this release's task completion tracker is a detached actor, which
     goes on writing to `jobs`, `users` and `file_quota_reservations` without an
     API, and which the previous release reuses instead of starting its own.
     With `ray.enabled: true`, delete the Ray pods and wait for the new ones, as
     in upgrade step 1: no OpenRAG actor runs on them until an API starts. On an
     external cluster, remove every actor in the `openrag` Ray namespace, from a
     machine with the cluster's Ray and Python versions:

     ```bash
     python -c 'import ray, time; ray.init(address="ray://<Ray head>:10001", namespace="openrag"); [ray.kill(ray.get_actor(n), no_restart=True) for n in ray.util.list_named_actors()]; [time.sleep(1) for _ in range(120) if ray.util.list_named_actors()]; print(ray.util.list_named_actors() or "none left")'
     ```

     `ray.kill` returns before the actor is gone, so the command waits up to two
     minutes for the namespace to empty. Go on only once it prints `none left`;
     run it again otherwise. That leaves the actors of other namespaces alone.
     Retiring this release's indexer generation, as in
     [Retire an old indexer actor generation](/openrag/documentation/deploy_ray_cluster/#retire-an-old-indexer-actor-generation),
     is not enough: it removes only the dispatcher and workers.
2. Downgrade the database to the last revision of the release you go back to,
   from this release's image, with `REVISION` set to that revision:

   | Release you go back to | `REVISION` |
   |---|---|
   | 2.3.6, 2.3.7 | `f4a5b6c7d8e9` |
   | 2.3.5 | `f3a4b5c6d7e8` |
   | 2.3.2 to 2.3.4 | `5e6d7c8b9a01` |
   | 2.3.0, 2.3.1 | `a7b8c9d0e1f2` |

   A previous release that applies migrations, at startup or through its chart's
   migration Job (a `pre-upgrade` hook running `upgrade head`), fails on a
   revision it doesn't know, and this release adds several,
   [where uploaded files are stored](#openrag-238-where-uploaded-files-are-stored)
   among them. Run it only once this release is stopped: downgraded while it still
   serves, its code would write `object_key` to rows again, and a pod that
   restarts with `runMigrationsInApp` would upgrade the database again.

   The downgrade drops what those migrations added, and upgrading again does not
   bring it back: besides `object_key`, the indexing queue's columns of `jobs`,
   `files.indexed_by_job`, each user's `unfinished_jobs_limit`, and
   `queue_superseded_uploads`, so the replaced uploads it lists for deletion stay
   in the store. What the upgrade changed in the retrieval presets stays changed
   (see [query expansion removed](#openrag-238-query-expansion-removed)):
   the `multiquery` and `hyde` presets it deleted don't come back, and a kept one
   no longer has a `type`, so the previous release runs it as `single`.
   - **Docker Compose**, from the checkout of this release:

     ```bash
     $DC run --rm --no-deps $SVC uv run --no-dev alembic \
       -c /app/openrag/services/persistence/migrations/alembic/alembic.ini downgrade "$REVISION"
     ```

   - **Kubernetes:** with the Deployment at zero there is no pod to run it in, so
     run it as a Job made from the Deployment's pod template, without its labels
     (the Deployment would otherwise take the pod over and delete it, and the
     Service would send it traffic), its probes, ports and GPU:

     ```bash
     JOB="openrag-downgrade-$(date +%s)"
     kubectl get deploy -n "$NS" "$FULLNAME-openrag" -o json \
       | jq --arg rev "$REVISION" --arg job "$JOB" '{apiVersion: "batch/v1", kind: "Job",
           metadata: {name: $job},
           spec: {backoffLimit: 0, template: {spec: (.spec.template.spec
             | .restartPolicy = "Never"
             | .containers |= map(select(.name == "openrag")
                 | del(.ports, .startupProbe, .readinessProbe, .livenessProbe,
                       .resources.requests."nvidia.com/gpu", .resources.limits."nvidia.com/gpu")
                 | .command = ["uv", "run", "--no-dev", "alembic", "-c",
                     "/app/openrag/services/persistence/migrations/alembic/alembic.ini",
                     "downgrade", $rev]))}}}' \
       | kubectl create -n "$NS" -f - \
       && for _ in $(seq 360); do  # up to 30 minutes
         kubectl get job -n "$NS" "$JOB" \
           -o jsonpath='{.status.conditions[?(@.status=="True")].type}' | grep -Eq 'Complete|Failed' && break
         sleep 5
       done
     kubectl get job -n "$NS" "$JOB" -o jsonpath='{.status.conditions[?(@.status=="True")].type}{"\n"}'
     kubectl logs -n "$NS" job/"$JOB"
     ```

     Go on only if the conditions it printed include `Complete`, not `Failed`. If
     it printed none, the Job has not finished in 30 minutes, or never started:
     `kubectl describe job -n "$NS" "$JOB"` says which. A Job still running is
     still downgrading: don't delete it, which would stop the downgrade midway.
     Run the `for` loop and the two `kubectl` commands after it again, without
     the `JOB=` line and the `kubectl create` before them; in a new shell, first
     set `JOB` to the Job's name (`kubectl get jobs -n "$NS"`). Delete the Job
     once it has finished, or if it never started,
     `kubectl delete job -n "$NS" "$JOB"`.

   Then check that the database is at `REVISION`: in the OpenRAG database,
   `SELECT version_num FROM alembic_version` returns it, and only it. Run it as
   the `DELETE` of upgrade step 2 is run, for example on Docker Compose with the
   bundled PostgreSQL:
   `$DC exec rdb psql -U "$PG_USER" -d "$DB" -tAc "SELECT version_num FROM alembic_version"`.
   Don't go on otherwise: the previous release would fail on it, or start on a
   schema it doesn't expect.
3. Empty the table, as in upgrade step 2 (PostgreSQL has not restarted this
   time, so its wait returns at once).
4. Start the previous release: on Docker Compose, first remove this release's
   queue worker if you ran it, `$DC --profile queue rm -sf indexing-worker-cpu` from
   this release's checkout (the previous release's compose file has no such
   service, so its `up` would leave the stopped container behind as an orphan),
   then `$DC up -d` from the previous release's checkout;
   on Kubernetes, the `helm upgrade` commands of upgrade steps 1 and 3 with the
   previous chart's `--version` and the values you deployed it with, recreating
   the Ray pods between them as in upgrade step 1. Not `helm rollback`: without a
   revision it goes back to the previous Helm revision, which, if you upgraded
   with the numbered steps above, is the `helm upgrade` of upgrade step 1: this
   release with no replica. When it does go back to the previous release, with
   `ray.enabled: true` it starts that release's pods while the Ray pods still run
   this release's template, since nothing recreates them.

   Still on Kubernetes, with the bundled PostgreSQL, check the image those values
   give it before you deploy them, as the previous chart does not pin one:

   - If they set `postgresql.image.digest`, or a `postgresql.image.tag` other than
     `latest`, compare that image's major version with the data directory's
     (`PG_VERSION`, read as in
     [the bundled PostgreSQL image](#openrag-238-the-bundled-postgresql-image)).
     Keep the image if they match. If they don't, for example because you restored
     into PostgreSQL 18 for the upgrade and these values still pin 17, PostgreSQL
     would not start: replace their `postgresql.image` with the registry,
     repository, tag and digest of the image this release runs.
   - Otherwise (a `registry` or `repository` alone pins nothing), add this release's
     image digest to them as `postgresql.image.digest` (its value in
     `helm show values oci://ghcr.io/linagora/openrag-stack --version "$CHART_VERSION"`),
     and keep it there for the previous release's later upgrades. Without it, the
     previous chart runs the sub-chart's `latest`, which follows the newest
     PostgreSQL, majors included, and an image of another major than the data
     directory's does not start.

   If you add or replace a digest and the values take the image from a registry or
   repository of your own (`postgresql.image.registry`,
   `postgresql.image.repository` or `global.imageRegistry`), first check that it
   serves that digest, or the PostgreSQL pod cannot pull its image; if it does not,
   copy the image there with its digest unchanged (`skopeo copy --all`).

   Then start the previous release's MCP server, if you run one.

This keeps the previous release from misreading this release's sessions, but its
own problem comes back: when the API and PostgreSQL are in different time zones,
logins can fail, or a session can stay valid after its expiry.

## OpenRAG UNRELEASED: indexing without Ray

Nothing changes unless you ask for it: `INDEXING_BACKEND` stays `ray`. With
`INDEXING_BACKEND=queue`, uploads wait in the `jobs` table of PostgreSQL, queue
workers index them, and neither the API nor the MCP server starts Ray.

What differs on `queue`:

- **Audio** needs a speech-to-text endpoint. The bundled Whisper runs on Ray, so
  the API refuses to start until `AUDIOLOADER=OpenAIAudioLoader`.
- **A PDF read by Marker or Docling** waits for a worker of its own lane,
  `gpu-marker` or `gpu-docling`, and so does every email when `PDFLOADER` is one of
  them. Compose has a worker for the `cpu` lane only:
  keep `PDFLOADER=PyMuPDFLoader`, and no preset with another parser, unless you run
  such a worker yourself (`python -m di.indexing_worker --lane gpu-marker`). The
  `legal` and `finance` presets created at startup are such presets: they read PDFs with
  Marker, so change their `parsing_strategy` before using them. A file whose lane has no
  worker stays `QUEUED`, and `/ready` doesn't report it.
- **`extractText`** refuses a PDF whose loader is Marker or Docling with
  `409 PDF_LOADER_NEEDS_RAY`.
- **A second replace of a file being indexed** is accepted, and the last one wins.
  See [Concurrent operations on one file](/openrag/documentation/api/#concurrent-operations-on-one-file).
- **Ray Serve and Ray clusters** don't apply: the API refuses to start with
  `ENABLE_RAY_SERVE=true` or a `RAY_ADDRESS`.
- **LLM concurrency** is split between chat and indexing. See
  [LLM concurrency with `INDEXING_BACKEND=queue`](#openrag-unreleased-llm-concurrency-with-indexing_backendqueue).

The Helm chart does not deploy queue workers yet: keep `ray` on Kubernetes.

To move a Docker Compose deployment to `queue`, from `infra/compose/`:

1. Stop sending files, and wait until no indexing task is active
   (`GET /queue/tasks?task_status=active`). A task still on Ray when Ray stops is lost: on
   `queue` it ends `FAILED` a few minutes later, without a callback.
2. In `.env`, set the four variables. Generate the key once, and give the same one to
   every process:

   ```sh
   python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
   ```

   ```sh
   INDEXING_BACKEND=queue
   FILE_FENCES=postgres
   INDEXING_SECRETS_KEY=<the key>
   AUDIOLOADER=OpenAIAudioLoader
   ```

3. Start the API and the worker. Name both profiles: `--profile queue` alone starts the
   worker but leaves the API as it was, on `ray`. The worker then fails that API's tasks
   that take over 5 minutes, even while they run, and nothing at startup warns of it.

   ```sh
   docker compose --profile "" --profile queue up -d    # GPU deployment
   docker compose --profile cpu --profile queue up -d   # CPU deployment
   ```

4. Check that `GET /ready` lists `queue` instead of `ray`, then send a file and follow
   its task until `COMPLETED`.

To go back, stop sending files, and wait until no task is active with the worker still
running: nothing on `ray` runs the jobs left in the queue. Then stop the worker
(`docker compose --profile queue stop indexing-worker-cpu`), set `INDEXING_BACKEND=ray`
and `AUDIOLOADER` as before, and run `docker compose up -d` (`docker compose --profile cpu up -d`
on a CPU deployment). Keep `FILE_FENCES=postgres`
and `INDEXING_SECRETS_KEY`. If jobs were left in the queue, the API logs an error with their
count at startup: an admin fails them with `POST /queue/fail-unserved`, which sends their
callbacks. See `INDEXING_BACKEND` in `env_vars.md`.

## OpenRAG UNRELEASED: LLM concurrency with `INDEXING_BACKEND=queue`

This concerns you only if you move a deployment from `INDEXING_BACKEND=ray` to
`queue`. With `ray`, indexing (contextualization, topic tags) and chat's
map-reduce share `LLM_SEMAPHORE`. With `queue`, `LLM_SEMAPHORE` bounds chat's
map-reduce only, and indexing has its own budget, `LLM_INDEXING_CONCURRENCY`,
which is `LLM_SEMAPHORE` when unset. Indexing and the map-reduce together can
then send up to twice `LLM_SEMAPHORE` at once. To keep the load your
`LLM_SEMAPHORE` allowed, split it between the two: for example,
`LLM_SEMAPHORE=10` becomes `LLM_SEMAPHORE=4` and `LLM_INDEXING_CONCURRENCY=6`.
Chat's answers and the rewriting of the question take no permit, on either
backend: leave the endpoint room for them on top of these two budgets.

With `queue`, these budgets, `VLM_SEMAPHORE` and `EMBEDDER_GLOBAL_CONCURRENCY`
are divided among `CONCURRENCY_LIMITER_PODS` pods, and a value below 1 stops the
API or worker at startup. See `env_vars.md`. Speech to text is unchanged: each
STT endpoint keeps its own limit.

## OpenRAG 2.3.7: the reranker model revision

On 2026-11-21, `Alibaba-NLP/gte-multilingual-reranker-base`, the default reranker
model, switched to a configuration that the Transformers version in the bundled
Infinity 0.0.77 image cannot read. A reranker that downloads the model again, for
example after the 2.3.6 `docker compose down` and `up -d`, fails at startup with
``model type `gte` but Transformers does not recognize this architecture``.

From OpenRAG 2.3.7, the Docker Compose reranker loads that model at the last
revision before the change. Set `RERANKER_REVISION` to load another one. A
different `RERANKER_MODEL` loads its default branch, as before. See
[Reranker configuration](/openrag/documentation/env_vars/#reranker-configuration).

The Helm chart does not pin the revision. On Kubernetes, with the default model,
add the revision to the reranker's flags in your values:

```yaml
reranker:
  extraArgs: ["--revision", "8215cf04918ba6f7b6a62bb44238ce2953d8831c"]
```

If `reranker.extraArgs` already holds flags, append these two to the list. If it
already sets `--revision`, change that value instead of adding a second one.

## OpenRAG 2.3.6

During a failed-auth IP lockout, a recently validated `AUTH_TOKEN` can be
revalidated only when it uses the generated format: `or-` plus 32 lowercase
hex digits. A hand-chosen token outside that format still works normally, but
gets `429` during lockout. New Compose environments get the generated format
from `scripts/gen_env.py`; if you need admin calls to keep working through a
shared-IP lockout with an existing deployment, run
`printf 'or-%s\n' "$(openssl rand -hex 16)"` in a shell, save its output as
`AUTH_TOKEN`, and update its clients.

The Compose stack now declares its bridge subnet so it can reserve the bundled
proxy addresses. When upgrading an existing stack, schedule a service
interruption and recreate the project network from `infra/compose/`:

```sh
docker compose down
docker compose up -d
```

Before `down`, stop and disconnect any containers outside this Compose project
that use its network. Reconnect them after `up -d` recreates the network; an
attached external container can prevent removal and leave the stack stopped.
Use the same `-f` files and profiles that you use for the deployment on both
commands. Do not add `-v` to `down`, because that removes persistent volumes.
A full `up -d` alone may leave an existing network with its old subnet, and a
service-only update can stop that service while failing to remove the network.
If you explicitly set `UVICORN_FORWARDED_ALLOW_IPS`, include loopback and the
exact admin UI proxy address. With the TLS overlay, remove broad ranges such as
`172.16.0.0/12`, which include NPM's address. Do not add the NPM address while
private-network clients can set `X-Real-IP` at NPM. Until NPM's forwarding
behavior is hardened, requests through NPM share its address for both the
`/auth/*` and failed-login rate limits. The forwarded HTTPS scheme is ignored,
so most generated API links remain `http`; `PREFERRED_URL_SCHEME=https` only
corrects links from the indexing API. Trust other proxy addresses only after
verifying their forwarded-header behavior. If Compose reports `Pool overlaps with other one on this address
space`, choose an unused range and set `OPENRAG_COMPOSE_SUBNET`,
`OPENRAG_COMPOSE_DYNAMIC_RANGE`, and `OPENRAG_ADMIN_UI_PROXY_IP`; with the
TLS overlay, set `OPENRAG_NPM_PROXY_IP` as well. Keep both proxy addresses
inside the subnet and outside the dynamic range.

## 2.3.0 or 2.3.1 to a later 2.3.x

The fence that holds a file while an orphaned indexing worker may still write to
it lives in the Ray actors, and these upgrades keep the indexer generation `v13`,
so actors already running are not replaced. On a shared Ray cluster
(`ray.enabled: true`, or an external cluster) restart the Ray cluster once after
the upgrade, at a time when no indexing is running, so the actors are recreated,
then OpenRAG, which does not reconnect to a new Ray head: with the chart's cluster,
as in [recreate the Ray pods](#openrag-235-on-kubernetes-recreate-the-ray-pods).
Until then the API logs a warning that the running Ray actors predate the fence.
With Ray inside the OpenRAG pod or container (`ray.enabled: false`, or Docker
Compose without a separate Ray cluster), the upgrade restarts Ray and recreates
the actors on its own. See
[Upgrades that keep the generation](/openrag/documentation/kubernetes/#upgrades-that-keep-the-generation).

From OpenRAG 2.3.2, `MARKER_PDFTEXT_WORKERS` is ignored: Marker runs pdftext with
one worker, inside the Marker child, so its processes no longer outlive a crashed
worker. Remove the setting; the Marker worker logs a warning while it is above 1.
`MARKER_PARSE_MEMORY_LIMIT_MB` no longer needs to be divided by
`1 + MARKER_PDFTEXT_WORKERS`: size it for one process.

From OpenRAG 2.3.2, the bundled object store runs SILO, the maintained MinIO
fork, instead of the unpatched MinIO build. The switch is one-way, so back up
the MinIO, etcd and Milvus data first. On Kubernetes, stop every MinIO pod
before `helm upgrade`, and set `minioCredentials.accessKey` and `secretKey`: the
chart refuses to install without them. Deployments on an external S3 store are
not affected. Follow
[Object storage upgrade (MinIO to SILO)](/openrag/documentation/minio_silo_upgrade/)
before upgrading.

From OpenRAG 2.3.2, a default prompt that still holds the text an earlier release
seeded is replaced with the bundled template at startup. Defaults you edited or
renamed, and named prompts, are kept. In every deployment this replaces an
untouched `query_contextualizer` default; in one first installed on 2.1.x, also
the `sys_prompt` and `spoken_style_answer` defaults. To keep an earlier text, copy it
into a named prompt before you upgrade: rolling the image back does not restore
it. While 2.3.0 or 2.3.1 instances still run beside 2.3.2 ones, set
`PROMPTS_REFRESH_DEFAULTS=false`, and remove it once they have stopped. See the
[Prompt Library](/openrag/documentation/api/#-prompt-library).

From OpenRAG 2.3.2, `enable_thinking: false` reaches the model's chat template;
earlier releases dropped it. A model with a Mistral tokenizer rejects it with a
400, so remove `enable_thinking` from the `extra` of that model's endpoint, on the
Models page or with `PUT /model-endpoints/{model_type}/{name}`, which replaces
`extra`: send the rest of it back. `LLM_ENABLE_THINKING` and `VLM_ENABLE_THINKING`
are only copied into an endpoint when it is first created, so changing them does
not change an existing endpoint: to turn thinking off on a Qwen3 endpoint, set
`"enable_thinking": false` in its `extra` the same way. `OPENAI_LOADER_ENABLE_THINKING`
is read from the configuration: leave it unset for a Mistral-tokenizer OCR model.
See [Model Endpoints](/openrag/documentation/api/#-model-endpoints).

The default similarity threshold is now `0.2`. The threshold filters the semantic
(embedding) search only, before it is merged with the keyword search, and with
the default embedder relevant passages score about 0.2-0.7, so the old values
often emptied the semantic side. Retrieval results change: more passages come
from the semantic search, mostly for questions in another language than the
documents and for abbreviations. Each path reads its own value, so to keep the
old behavior, set it back where that path reads it:

- Chat uses the `similarity_threshold` of the partition's retrieval preset. A
  migration sets it to `0.2` in every retrieval preset that still holds exactly
  `0.6`, and a rollback does not restore `0.6`. A preset without the key, such
  as the seeded `multiquery` and `hyde`, follows the new default of `0.2` (it was
  `0.6`). A preset holding any other value keeps it. To keep `0.6`, set it in the
  preset after the upgrade.
- `GET /search` defaults to `0.2` (it was `0.75`). Pass `similarity_threshold` in
  the request to keep the old value; the preset does not change it.
- The MCP search tool reads `OPENRAG_MCP_SIMILARITY_THRESHOLD`, now `0.2` (it was
  `0.8`). Set the variable to keep the old value; the preset does not change it.
- `SIMILARITY_THRESHOLD` is now `0.2` (it was `0.6`). It is read only when no
  partition is loaded.

## OpenRAG 2.3.6 on a shared Ray cluster: file quota during the upgrade

From OpenRAG 2.3.6, an upload by a user with a file quota takes a slot when it is
accepted and holds it in Postgres until the file is recorded in the catalog,
or until cleanup gives the slot back when the task fails or is cancelled.
Admins and users without a limit take no slot. Uploads queued before the upgrade
hold no slot. With Ray inside the OpenRAG pod or container, the upgrade restarts
Ray and those tasks are gone. On a shared Ray cluster (`ray.enabled: true`, or an
external cluster), the previous release's indexer workers keep running the tasks
they had queued, and until those tasks finish a user's new uploads are accepted
as if they were not there: a user with uploads queued at the time can end up over
their quota by that many files. When upgrading from a release older than 2.3.5,
the [2.3.5 note below](#openrag-235-on-a-shared-ray-cluster-stop-indexing-first)
applies as well, and those queued files can stay `SERIALIZING` instead.

To avoid it, stop upload traffic, wait until no indexing task is queued or
running, upgrade, and resume uploads once every old replica has stopped. A user
who did go over their quota can upload again once their file count is below the
limit: they delete enough files to get below it, or an administrator raises the
quota above their current count.

## OpenRAG 2.3.6: Chainlit identifies users by account id

Chainlit now identifies each user as `openrag-user:<id>`, the OpenRAG account id,
instead of the display name, the email or `User #<id>`. Display names can be shared
by several accounts, and Chainlit keys its persisted users, and so the ownership
of chat threads, on that identifier. The name a user sees is unchanged.

Every chat user logs in again once after the upgrade: Chainlit sessions from the
previous release still name the old identifier, so they are refused.

The rest only matters if Chainlit chat history is persisted: `CHAINLIT_DATALAYER_COMPOSE`
or `DATABASE_URL` is set for OpenRAG, as
[Chainlit data persistency](/openrag/documentation/chainlit_data_persistency/) sets it up.
Under the previous release, accounts that shared a Chainlit user could open each
other's threads, and the source links in those threads carry the API token, or in
OIDC mode the session, they were signed in with. The database does not record
reliably which accounts shared one, so the two steps below hold every thread from
before the upgrade and replace every credential:

- Each user starts with an empty chat history. The threads from before the upgrade
  stay in the database, but no account can open them.
- Every account needs a new API token, API clients included.

Run both steps once no instance of the previous release is running, ideally after
stopping it and before starting 2.3.6. Step 2 ends by starting OpenRAG.

#### 1. Hold the threads

A Chainlit user named `openrag-user:<id>` goes to account `<id>` at its next login,
threads included. One may predate 2.3.6: the previous release named Chainlit users
after the display name, so an account could make one by taking that name, and the
rename statements this page first gave for 2.3.6 could give an account another's
threads. And any signed-in user can read a shared thread. Run this in the Chainlit
data-layer database: it moves those users aside, under a name no login produces,
and stops sharing every thread:

```sql
BEGIN;
UPDATE "User" SET identifier = 'pre-2.3.6:' || identifier || ':' || id WHERE identifier LIKE 'openrag-user:%';
UPDATE "Thread" SET metadata = metadata::jsonb - 'is_shared' - 'shared_at' WHERE metadata::jsonb -> 'is_shared' IS NOT NULL;
COMMIT;
```

If 2.3.6 already ran, this also moves aside the users it created, with the threads
written since the upgrade. Each user gets a new Chainlit user at the next login.

#### 2. Replace every API token and sign everyone out

Run this on the OpenRAG database. It removes the token of every account but
account 1, and ends every OIDC session:

```sql
BEGIN;
UPDATE users SET token = NULL WHERE id <> 1;
UPDATE oidc_sessions SET revoked_at = now() AT TIME ZONE 'UTC' WHERE revoked_at IS NULL;
COMMIT;
```

Then, before starting OpenRAG, or recreating it if 2.3.6 is running:

- Set a new `AUTH_TOKEN`. OpenRAG writes it to account 1 at each start. If you did
  not set it before, you can remove it again afterwards: account 1 keeps the
  token.
- For an account in `auth.seed_users`, change its configured token, which OpenRAG
  also writes back at each start.
- Set a new `CHAINLIT_AUTH_SECRET`. Chainlit signs its logins with it, and a login
  lasts 15 days, restarts included.

Generate each new value with `printf 'or-%s\n' "$(openssl rand -hex 16)"`: an
`AUTH_TOKEN` in that format is still checked during a failed-auth lockout (see
[OpenRAG 2.3.6](#openrag-236)), and each value must be at least 12 characters.
With Compose, put these values in the environment file 2.3.6 reads, the one
`OPENRAG_ENV_FILE` names (`infra/compose/.env` by default): 2.3.6 ignores
`SHARED_ENV`. If your settings are still in a `SHARED_ENV` file, move them first, as
[OpenRAG 2.3.6: credential checks and embedder sync](#openrag-236-credential-checks-and-embedder-sync)
describes.

Start or recreate OpenRAG, so that it reads the new values: with Compose,
`docker compose up -d`, since `docker compose restart` keeps the old ones. With
`ray.enabled: true` on Kubernetes, also delete the Ray pods, which keep the old
values until recreated (and run the API under Ray Serve)
(`kubectl delete pod -n <release namespace> -l ray.io/cluster=<fullname>-raycluster`),
and once the new ones are Ready, restart the API pods:
`kubectl rollout restart -n <release namespace> deployment/<fullname>-openrag`. An
OpenRAG pod connected to the old Ray head does not reconnect, and stays live but not
ready. The same command restarts the API pods with `env.existingSecret` or an external
secrets provider, where changing the Secret does not restart them (the chart's
`checksum/secret` only covers chart values); with `ray.enabled: true`, run it after the
new Ray pods are Ready.
Then check that account 1's old token is refused. If it still works, a process that
started with the old value put it back, as an old pod can during a rolling update: once
no old pod is left, restart the API once more (see
[Rotating a secret](/openrag/documentation/kubernetes/#rotating-a-secret)).

Every chat user signs in again. In token mode, the chat login takes the account's API
token as its password. An account in `auth.seed_users` signs in with the new token
configured above; do not regenerate it, since the next start writes the configured
one back. Every other account but account 1 needs a regenerated token
(`POST /users/{id}/regenerate_token`, as an administrator) before its user can sign in
to the chat, as does any API client.

## OpenRAG 2.3.6: credential checks and embedder sync

Compose now checks service credentials before PostgreSQL, MinIO, Milvus initialization,
and bundled Grafana start. The first startup may need to download the `python:3.12-slim`
image. Empty required credentials always stop the dependent service; policy violations
also stop it unless `ALLOW_INSECURE_SECRETS=true`. In OIDC mode, confirm
`OIDC_TOKEN_ENCRYPTION_KEY` is a valid Fernet key before restarting.
**Breaking change:** Compose now uses `OPENRAG_ENV_FILE` to select the API and
preflight environment file. Compose ignores `SHARED_ENV`, even when it is exported
in the shell.

Check the environment file your API actually uses for an existing `AUTH_TOKEN`.
If that file intentionally leaves it unset, as some SSO installations do, skip
`gen_env.py` during this upgrade. Add
`OPENRAG_PREFLIGHT_UID` and `OPENRAG_PREFLIGHT_GID` by hand using the file owner's
IDs.
The generator adds every missing template setting, including a new `AUTH_TOKEN`
when it is absent. On startup that token replaces the stored admin token.

If that file already sets `AUTH_TOKEN`, run the generator as its owner. The
command `python3 scripts/gen_env.py` updates `infra/compose/.env` by default.
For a custom file, pass its absolute path with `--output`, for example
`python3 scripts/gen_env.py --output /srv/openrag/prod.env`. The script
preserves the token in the selected file, fills in missing template settings,
and migrates supported legacy `SHARED_ENV` paths. If it cannot resolve the old
path, configure the custom file as described below and remove `SHARED_ENV`.
The script reads a relative `SHARED_ENV` from the directory of the file it
updates, where Compose read it from `infra/compose/`: in a custom file stored
elsewhere, replace a relative `SHARED_ENV` with its absolute path first. If
`SHARED_ENV` names a second file, merge that file into this one and remove
`SHARED_ENV` before running the script, so that the steps below apply to one file.
The API read its settings from that file: where both files set the same setting,
such as `AUTH_TOKEN`, keep that file's value.
If you roll back to 2.3.5 Compose, point `SHARED_ENV` at the merged file, not the
file it named before: that one still holds the old values, such as the `AUTH_TOKEN`
replaced in the Chainlit section above.

Keep the environment file private. For any custom file, set `OPENRAG_ENV_FILE`
in that file to its own absolute path and pass the same path to Compose with
`--env-file` on every command. This makes Compose interpolation, the API, and
the preflights use the same settings.
The offline `gen_env.py --check` requires literal secret values. It reports
Compose references such as `VLM_API_KEY=${API_KEY}` because it cannot validate
the resolved value.

Before this change, `MODEL_ENDPOINT_SYNC_ON_BOOT=true` could change an env-managed embedder
URL while indexed files still depended on its vectors. Startup now holds
changes to the embedder URL, model, and provider when indexed files depend on the
saved configuration, and logs the affected fields. The indexed-data guard also detects vectors still
recorded on files after a cancelled swap, even when their partition now points to a
different embedder. Compare the environment with the saved endpoint in the admin API,
or apply the change there with `acknowledge_indexed_data=true`.

If the warning mentions a running embedder swap, let it finish or cancel it first.
The admin API refuses vector-configuration edits during a swap, even with
acknowledgement. Restart after the swap to retry boot sync; the indexed-data check
still applies. While a change is held, startup can rotate the API key only when the
saved URL and provider still match.

Existing embedder records with an explicit null `max_model_len` keep their
previous truncation behavior. To inherit the deployment limit, remove that
override through an acknowledged endpoint edit when indexed files depend on it.

## OpenRAG 2.3.5 on a shared Ray cluster: stop indexing first

The first 2.3.5 replica replaces the shared `TaskStateManager` actor left by any
earlier 2.3.x. Workers of the old release keep a handle to the replaced actor, so
a file they are still indexing loses its state writes and stays `SERIALIZING`.
On a shared Ray cluster (`ray.enabled: true`, or an external cluster), stop
traffic and wait until no indexing task is active before the first 2.3.5 replica
starts, as in
[Upgrades that change the indexer generation](/openrag/documentation/kubernetes/#upgrades-that-change-the-indexer-generation).
On an external cluster, retire the `v13` generation there. With Ray inside the
OpenRAG pod or container, nothing extra is needed.

## OpenRAG 2.3.5 on Kubernetes: recreate the Ray pods

With `LOG_FORMAT=json` (the chart's default), the chart now sets
`TQDM_DISABLE=1`, unless `env.config.TQDM_DISABLE` is set, so progress bars stop
breaking the JSON log stream. With `ray.enabled: true`, KubeRay does not
recreate Ray pods when the chart changes, and the pods already running keep
their bars. After `helm upgrade`, at a time when no indexing is running, scale
OpenRAG down, delete every Ray pod, head included, and scale OpenRAG back up once
the new pods are Ready: an OpenRAG pod connected to the old Ray head does not
reconnect on its own.

```bash
NS=openrag            # the release namespace
FULLNAME=openrag      # fullnameOverride; `kubectl get raycluster -n $NS` shows it as <FULLNAME>-raycluster
REPLICAS=$(kubectl get deploy -n "$NS" "$FULLNAME-openrag" -o jsonpath='{.spec.replicas}')
kubectl scale -n "$NS" deploy/"$FULLNAME-openrag" --replicas=0
kubectl wait -n "$NS" pod -l app.kubernetes.io/name=openrag,app.kubernetes.io/instance="$FULLNAME" \
  --for=delete --timeout=10m
kubectl delete pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster"
# Wait up to 10 minutes for KubeRay to create the head and every worker, then up to
# 10 more for them to be Ready, and only then scale OpenRAG back up and wait for its
# rollout, before resuming indexing. If it prints that a Ray pod is missing or not
# Ready, OpenRAG stays at zero: find the pod, then run the scale and rollout
# commands by hand.
WANT=$(kubectl get raycluster -n "$NS" "$FULLNAME-raycluster" -o jsonpath='{.status.desiredWorkerReplicas}') && WANT=$((1 + ${WANT:-0})) || WANT=
HAVE=0; [ -n "$WANT" ] && for _ in $(seq 120); do HAVE=$(kubectl get pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster" -o name | wc -l); [ "$HAVE" -ge "$WANT" ] && break; sleep 5; done
if [ -n "$WANT" ] && [ "$HAVE" -ge "$WANT" ] && kubectl wait -n "$NS" pod -l ray.io/cluster="$FULLNAME-raycluster" --for=condition=Ready --timeout=10m; then kubectl scale -n "$NS" deploy/"$FULLNAME-openrag" --replicas="$REPLICAS" && kubectl rollout status -n "$NS" deploy/"$FULLNAME-openrag"; else echo "The RayCluster could not be read, or a Ray pod is missing or not Ready: find out with kubectl get raycluster and kubectl get pod before going on."; fi
```

The same applies after any upgrade that changes an `env.config` value read by
Ray: the Ray containers read it only when they start.

## OpenRAG 2.3.5 on Kubernetes: settings the chart refuses with the embedded Ray

With `ray.enabled: false`, no `RAY_ADDRESS` and `ray.externalCluster: false` (the
default), each OpenRAG pod starts its own Ray. From OpenRAG 2.3.5, the chart refuses two kinds of settings that break
indexing in that mode. `helm upgrade` then stops before it changes anything, and
the error names the setting.

| The chart refuses | Why | What to change |
|---|---|---|
| `openrag.replicas` above 1 | Each pod has its own task state: each pod's job reconciler marks the jobs still queued on the other pods failed, cancelling a task only sees one pod, and, from 2.3.6, each pod's quota sweep gives back the upload slots the other pods hold once they are older than five minutes, so a user can go over their file quota. | Keep `openrag.replicas: 1`, or share one Ray cluster: `ray.enabled: true` together with `env.config.RAY_ADDRESS` (see [Notes](/openrag/documentation/kubernetes/#notes)), or an external cluster through `env.config.RAY_ADDRESS` with `ray.enabled: false`, and `ray.externalCluster: true` when `RAY_ADDRESS` comes from a Secret the chart cannot read. |
| Marker, Docling and Whisper workers that don't fit the OpenRAG pod's GPUs | Each worker reserves its `*_NUM_GPUS` of the pod's GPUs (`MARKER_POOL_SIZE` × `MARKER_NUM_GPUS`, `DOCLING_POOL_SIZE` × `DOCLING_NUM_GPUS`, `WHISPER_N_WORKERS` × `WHISPER_NUM_GPUS`). Ray keeps a fraction of a GPU on a single card, and takes a reservation of 1 or more as whole cards, so three workers at 0.6 do not fit on two GPUs. The workers that don't fit never start, and files sent to them fail after the parser's timeout. A preset can select Marker or Docling even when `PDFLOADER` names another parser, and Whisper transcribes audio by default, so the check applies to every deployment with a GPU in the pod, whatever order the workers start in. | Lower the pool sizes or the `*_NUM_GPUS` values, or give the pod more GPUs. A reservation above 1 must be a whole number. |

The chart can check the GPU settings only where it can read them: in `env.config`,
and in `env.secrets` when it renders the Secret itself. A `MARKER_*`, `DOCLING_*` or
`WHISPER_*` value in an `env.existingSecret` or in a secret from an external secrets
operator is not checked, and it overrides `env.config` at runtime. Keep these
settings in `env.config` only, removed from that Secret, or check the fit yourself.

The chart also drops `RAY_NUM_GPUS` from its defaults: OpenRAG never read it, so a
copy in your values does nothing.

With the embedded Ray, the OpenRAG Deployment now uses the `Recreate` strategy: an
upgrade stops the old pod before it starts the new one. A rolling update ran both
for a moment, each with its own Ray, and the new pod's job reconciler could mark
the old pod's queued jobs failed for good. Expect the API to be unavailable while
the new pod starts. With a shared Ray cluster, the rolling update is unchanged.

## OpenRAG 2.3.5 on Kubernetes: a larger venv volume

With `ray.enabled: true`, the Ray head installs the Python dependencies into the
`<fullname>-venv` volume when it first starts. They take about 7 GB, which left
little room in the former 10Gi default. From OpenRAG 2.3.5, that default is
20Gi, and an install that fails stops the Ray head's `init-venv-sync` init
container instead of being marked complete.

`helm upgrade` resizes the existing volume, which fails unless its StorageClass
sets `allowVolumeExpansion: true`. On a StorageClass that does not, keep
`persistence.volumes.venv.size: 10Gi` in your values, or delete the volume and
let the upgrade create it again.

If an earlier install failed, the volume can hold a half-installed environment
already marked complete, and the pods start on it. To install it again, delete
`/app/.venv/.ready` in the Ray head and restart the Ray head pod, then the Ray
workers and the OpenRAG pod.

## OpenRAG 2.3.5: Milvus 3.0.5

The tested upgrade from Milvus 3.0.2 to 3.0.5 needs no Milvus data migration
with the default message queue. Stop writes and take a verified backup first.
Milvus 3.0.5 removes server-side row-level security (RLS); if you rely on RLS,
hold the upgrade until an equivalent authorization control is in place and
validated. Follow the [Milvus 3.0.2 to 3.0.5 upgrade procedure](/openrag/documentation/milvus_migration/#upgrade-from-milvus-302-to-305).

## OpenRAG 2.3.5: how new chunks name their file

Two changes to chunks indexed after the upgrade. Chunks already indexed don't change.

- Contextualized chunks no longer have a `* filename:` line. The chunker's `[Source: ...]` header now names the file once, using the sanitized filename.
- `structured_section` no longer has a `prepend_heading_path` option. A preset that still sets it to `false` keeps loading and ignores it, so its new chunks get a header, which leaves less room for each chunk's body and can move chunk boundaries.

## OpenRAG 2.3.5: a partition named `all`

Search and chat use `all` to mean every partition you can access (`partitions=all`,
`openrag-all`). From 2.3.5 it is a reserved partition name, in any case and with or
without surrounding whitespace. A partition can no longer be created with that name, and
the files of one that already exists are no longer reachable through the API after
the upgrade.

Only an instance that ran 2.2.2 or earlier can have one. Check before you upgrade, in
the OpenRAG database:

```sql
SELECT partition FROM partitions WHERE lower(regexp_replace(partition, '[^[:alnum:]]', '', 'g')) = 'all';
```

The query also lists a name such as `a.l.l`, which is not reserved: only a name that
reads `all` once the whitespace around it is removed is. If it returns such a name,
upload that partition's files again into a partition with another name before you
upgrade. Don't delete or copy files out of the `all` partition first:
on 2.3.4 and earlier, those operations also reach files with the same ID in other
partitions.

## OpenRAG 2.3.4: the filename in `recursive_splitter` chunks

From OpenRAG 2.3.4, `recursive_splitter` puts the filename at the start of every
chunk, so a question like "what is report.pdf about?" can find it. This only
reaches files indexed after the upgrade. If you use `recursive_splitter`, or used
it before, run the script that
[adds the filename to chunks already indexed](/openrag/documentation/milvus_migration/#add-the-filename-to-chunks-already-indexed)
once after upgrading. It re-indexes nothing. Nothing changes for
`structured_section`, the default.

## OpenRAG 2.3.3 on Docker Compose: the Ray dashboard is not published

From OpenRAG 2.3.3, Docker Compose no longer maps port 8265. With the default
`RAY_DASHBOARD_HOST`, that mapping did not reach the dashboard anyway. To open it
while you need it, add `-f ray-dashboard.docker-compose.yaml` last, after
`-f docker-compose.yaml` and any other overlay. See
[Ray dashboard](/openrag/installation/docker/#ray-dashboard).

## OpenRAG 2.3.2 on Kubernetes: migration settings the chart refuses

From OpenRAG 2.3.2, the chart checks how the PostgreSQL migrations are applied, and refuses to
render values that leave them unapplied or that it cannot honour. `helm upgrade`
then stops before it changes anything in the cluster, and the error names the
setting to change. Render the new chart with your values first, as in
[Render the new chart offline](#render-the-new-chart-offline), to find out before
the upgrade.

| The chart refuses | What to change |
|---|---|
| `POSTGRES_RUN_MIGRATIONS` in `env.config` or `env.secrets` that disagrees with `postgresProvisioning.runMigrationsInApp`. This includes `POSTGRES_RUN_MIGRATIONS: "false"` set for a managed PostgreSQL while `runMigrationsInApp` is left at its default, `true`. | Remove `POSTGRES_RUN_MIGRATIONS` and set `runMigrationsInApp`, which the chart turns into that variable. |
| `POSTGRES_RUN_MIGRATIONS` in `env.config` or `env.secrets` with a value the app rejects at startup: anything but `true`, `1`, `yes`, `false`, `0`, `no` (in any case), or blank. | The same. |
| `runMigrationsInApp` set to anything but `true`, `1`, `yes`, `false`, `0` or `no`. | Set it to `true` or `false`. |
| `runMigrationsInApp: false` with `migrationJob.enabled: false`: nothing would apply the migrations. | Enable one of them, or set `postgresProvisioning.externalMigrations: true` if you apply them yourself. |
| `migrationJob.enabled: true` with `postgresql.enabled: true`: the Job runs before Helm creates the bundled PostgreSQL. | Turn the Job off and let the app apply the migrations. |
| With the Job on, a fullname ending in `-migration` of 50, 51, 58 or 59 characters, which would give a copy of the env the name of the app's ConfigMap or Secret. | Change the release name or `fullnameOverride`. |

The chart can check `env.secrets` only when it renders the Secret itself. Do not
put `POSTGRES_RUN_MIGRATIONS` in an `env.existingSecret` or in a secret from an
external secrets operator: that value replaces `runMigrationsInApp` unchecked.
See [Managed PostgreSQL](/openrag/documentation/kubernetes/#managed-postgresql).

## OpenRAG 2.3.2 on Kubernetes: one value for the reranker's model and port

The bundled reranker's model and port each have one value now:

- `reranker.model.id` replaces `reranker.rerankerModelName`. `env.config.RERANKER_MODEL`
  defaults to `'{{ .Values.reranker.model.id }}'`.
- `reranker.service.port` replaces `reranker.servicePort`. `env.config.RERANKER_BASE_URL`
  reads it.
- `reranker.command` is removed. The chart never read it; extra Infinity flags go in
  the new `reranker.extraArgs`.

A values file copied from an earlier chart still installs while each removed key
holds the same value as the key that replaces it, which is the case unless you
changed one of them. When they differ, the install fails and names the value to
fix. With the bundled reranker, that configuration was already broken: OpenRAG
named one model while Infinity reranked with another, or called a port Infinity
did not listen on. With an external reranker, `reranker.rerankerModelName` was
the model OpenRAG asked for: move it to `reranker.model.id`. Extra flags left in
`reranker.command` fail the same way, since they never applied.

When you delete a removed key, also check `env.config` and `env.secrets`: a copied
`env.config` still sets `RERANKER_MODEL` to `'{{ .Values.reranker.rerankerModelName }}'`
and `RERANKER_BASE_URL` from `reranker.servicePort`. The install fails while any
value reads a key you deleted, since it would render empty, and names the value to
change. Set `RERANKER_MODEL` to `'{{ .Values.reranker.model.id }}'` and
`RERANKER_BASE_URL` to the chart default, or remove both to take the defaults.

The reranker also has a startup probe now, and `reranker.probes` sets all three of
its probes. A start that hangs is restarted after 10 minutes instead of 2. See
[Kubernetes](/openrag/documentation/kubernetes/#notes).

## Changes in 2.3.0 for every deployment

This section applies to every upgrade from OpenRAG 2.2.1 or 2.2.2, on Kubernetes
or with Docker Compose. The [Kubernetes](#22x-to-230-on-kubernetes) and
[Docker Compose](#22x-to-230-with-docker-compose) procedures below include its
steps, except the changes on the client side: API clients and metrics scrapers.

The upgrade needs a **maintenance window**: the Milvus collection must be migrated
while nothing writes to it, and searches and uploads fail until the migration
finishes. Each procedure has three parts:

1. **Before the maintenance window**, with no downtime: check the new chart or
   `.env`, the secrets and the default embedder.
2. **During the maintenance window**: stop traffic, back up, upgrade, migrate the
   Milvus collection, verify.
3. **Rolling back**, if something goes wrong: restore the backups. Compose can
   also undo the migrations without them, under conditions.

### What changes

| Change | Impact on an existing deployment |
|---|---|
| Milvus schema version 3: one vector field per embedder | Manual migration, run once. Until it runs, every search answers `503` and uploads fail. OpenRAG 2.3.0 to 2.3.4 still report ready; from 2.3.5, `/ready` fails with `checks.milvus: migration_required`. The old `vector` field is dropped. |
| New PostgreSQL migrations | Applied when OpenRAG 2.3.0 starts, or on Kubernetes by the migration Job if you enabled it. |
| Chat and text completion responses: `extra` and its source entries | `extra` is a JSON object instead of a JSON-encoded string, and each document source puts the chunk's metadata under `chunk`. Clients must be updated. |
| `GET /metrics` | The admin token is refused (`403`); scrapers need `METRICS_TOKEN`, unless unauthenticated scrapes are enabled (see [Metrics scraping](#metrics-scraping)). |
| Secret checks | OpenRAG refuses to start if a secret is too short or still set to a published example value; see [Secrets](#secrets). |
| Ray | Indexer actors change protocol: tasks running when the old version stops are lost. |
| Readiness | `GET /ready` is new: it fails while PostgreSQL, Milvus or Ray is unreachable, and reports the model endpoints. |
| vLLM embedder | Runs on vLLM `v0.30.0` with `--runner pooling --convert embed`. |
| Logs | Written to stderr only; the `logs` volume is no longer mounted. |

### Update API clients

In chat completion responses, streamed or not, and in text completion responses,
`extra` is now a JSON object. Up to 2.2.2 it was a JSON-encoded string that clients had to parse with
`json.loads`; clients must stop doing so. Its keys are unchanged; they are listed in
[API — Response: the `extra` field](/openrag/documentation/api/#response-the-extra-field).

Each document entry in the source lists of `extra` (`sources`, `presented_sources`,
`cited_sources`, …) now nests the chunk's metadata under `chunk`:

```json
{
  "source_type": "document",
  "chunk": { "filename": "report.pdf", "file_id": "…", "partition": "…", "…": "…" },
  "rerank_score": 0.646,
  "chunk_url": "https://<host>/extract/<chunk id>",
  "file_url": "https://<host>/static/<chunk id>"
}
```

A client that read `sources[i].filename` must read `sources[i].chunk.filename` now.
`rerank_score`, new in 2.3.0, is present only when a reranker ran. Web entries
(`source_type: "web"`) are unchanged.

Other requests that 2.2.x accepted, or answered differently:

- **`Content-Type`.** A JSON body sent without `Content-Type: application/json`
  is answered `422`.
- **Uploads.** A file whose content does not match its extension (PDF, images,
  DOCX, PPTX, `.doc`) is refused with `415`. A second `POST` of a file that is
  still indexing is refused with `409 DOCUMENT_INDEXING_IN_PROGRESS`, which gives
  the running task's status URL; `PUT` is unchanged. A document that produces no
  chunks ends its task `FAILED` (`NO_INDEXABLE_CONTENT`), and its callback
  reports `"error"`, instead of being reported as indexed.
- **Workspaces.** Workspace IDs are unique per partition, so two partitions can
  use the same ID. A search over several partitions that finds the ID in more
  than one answers `422 WORKSPACE_AMBIGUOUS`. Deleting a workspace no longer
  deletes the files indexed before the upgrade; a file uploaded with
  `workspace_ids` from 2.3.0 on is deleted with its last workspace.
- **Error statuses.** A model provider that answers `401` or `403` is reported
  as `502` (`400` when the request overrode the endpoint with its own key). Milvus
  errors return their own status and `VDB_*` code instead of `500`, and reranker
  errors keep the reranker's status instead of `503`.
- **Task logs.** `GET /indexer/task/{task_id}/logs` is removed, and so is the MCP
  `get_task_logs` tool. `GET /indexer/task/{task_id}/error` still returns a failed
  task's error.
- **Embedders (admin API).** A partition's `embedder` must name a registered
  endpoint (`422`). Changing it once the partition holds files is refused
  (`409 PARTITION_HAS_INDEXED_FILES`). Editing the URL or model of an embedder
  endpoint that has indexed files needs `acknowledge_indexed_data: true`
  (`409` otherwise), and deleting an embedder that a partition uses is refused
  (`409`).

### Metrics scraping

`GET /metrics` no longer accepts the admin token. Either:

- set `METRICS_TOKEN`, and have your scraper send it as a bearer token; or
- on a network only your scraper reaches, leave `METRICS_TOKEN` unset and set
  `METRICS_ALLOW_UNAUTHENTICATED=true`.

With neither, every scrape gets `403`. See
[Prometheus metrics](/openrag/documentation/prometheus_metrics/).

### Secrets

OpenRAG 2.3.0 refuses to start, with an error naming the variable, when:

- `AUTH_TOKEN`, `POSTGRES_PASSWORD`, `CHAINLIT_AUTH_SECRET`, `MINIO_SECRET_KEY` or
  `GRAFANA_ADMIN_PASSWORD` is shorter than 12 characters;
- a secret is set to a value the project publishes as an example, such as the
  defaults of the 2.2.x `.env.example`.

The rules are in
[Environment variables — What will be refused](/openrag/documentation/env_vars/#what-will-be-refused).

Changing a secret of a deployment that already holds data needs care:

- **PostgreSQL password.** If your current password passes the rules, keep it.
  The bundled PostgreSQL reads the password from your configuration only once,
  when it creates the database. To change it afterwards, you must change it in
  both the configuration and the database (`ALTER ROLE`). The procedures below
  show when. Do not change it in the database before the window: 2.2.x could no
  longer connect. Pick a value without quotes or `$`, such as the output of
  `openssl rand -hex 16`, because the commands below wrap it in single quotes.
- **`AUTH_TOKEN`** is the admin user's token: clients using it need the new value.
- **`CHAINLIT_AUTH_SECRET`**: changing it signs out every chat session.
- **`GRAFANA_ADMIN_PASSWORD`** (Compose monitoring overlay): like PostgreSQL,
  Grafana sets the admin password only when it creates its database. Change it
  in Grafana too, once the overlay runs, with `$DC` set as in the
  [Compose procedure](#22x-to-230-with-docker-compose):
  `$DC exec grafana grafana cli admin reset-admin-password '<new password>'`.
  Grafana keeps it through a rollback: set the old one back the same way.
- **Milvus's object storage keys** (`MINIO_ACCESS_KEY` and `MINIO_SECRET_KEY`
  with Compose). Milvus v3.0.1, which 2.2.1 and 2.2.2 run, writes both to its log
  on every compaction attempt. Milvus v3.0.2, which 2.3.0 ships, no longer does,
  but the lines already written stay. If you keep Milvus logs or ship them to a log system,
  change the keys during the upgrade. MinIO and Milvus must restart together with
  the new pair; with Compose, [Update `.env`](#update-env) says how.

### Check the default embedder

When 2.3.0 migrates the database, partitions that hold files and use the
`default` embedder are tied, for good, to the embedder endpoint marked as
default. If such partitions exist and there is not exactly one default
embedder, this migration stops: OpenRAG answers `503`, or `helm upgrade` fails
if the Helm migration Job runs the migrations.

Before the window, run this query in OpenRAG's database (the commands for each
deployment are below):

```sql
SELECT name FROM model_endpoints WHERE model_type = 'embedder' AND is_default;
```

It should return one row. If not, mark one embedder endpoint as the default
before upgrading, in the admin UI or through the admin API. Choose the embedder
those partitions were indexed with: the choice is permanent, and the Milvus
migration moves their vectors into that embedder's field.

If 2.3.0 already stopped on this migration, its admin UI is down. Set the
default in the database instead, then check that the query above returns one
row:

```sql
UPDATE model_endpoints SET is_default = (name = '<endpoint name>') WHERE model_type = 'embedder';
```

Then apply the migrations again:

- With Docker Compose, or on Kubernetes when OpenRAG applies them itself (the
  default): restart OpenRAG.
- On Kubernetes with the migration Job: run `helm upgrade` again.
- On Kubernetes with both off: run them by hand as in
  [Kubernetes step 4](#4-upgrade-the-release), then restart OpenRAG.

Rolling back from the backups undoes this choice; the Compose rollback without
backups does not.

### If you ran a development build

If that build ran the version 3 Milvus migration on Milvus v3.0.1, upgrade
Milvus to v3.0.2 before continuing. The old Milvus version cannot compact the
segments created by that migration; restarting v3.0.1 or rerunning the
migration will not fix it. The 2.3.0 Compose files and Helm chart use v3.0.2.

If a development build from 22 to 28 September 2026 migrated your collection to
version 3, that migration rounded chunk section IDs, which breaks neighbour-chunk
expansion. The 2.3.0 migration does not repair them: after upgrading, re-index
the files that were indexed before that migration. A Milvus
dry run that prints version `3` means a development build already migrated the
collection; whether that copy rounded the IDs depends on the date it ran.

## 2.2.x to 2.3.0 on Kubernetes

This section upgrades a running Helm release of OpenRAG to 2.3.0. It applies to a
release installed from chart `0.6.4` (OpenRAG 2.2.1) or `0.6.5` (OpenRAG 2.2.2),
and to a release installed from a `-dev` chart built from the development branch
before 28 September 2026. Run it on a staging copy of your release before
production.

:::caution
The steps were derived from the 2.3.0 chart and code. The in-pod Milvus migration
(step 5) has not yet been rehearsed on a production-sized collection; its duration
grows with the number of chunks.
:::

The commands below use these variables:

```bash
NS=openrag                 # the release namespace
RELEASE=openrag            # the Helm release name
FULLNAME=openrag           # fullnameOverride; `kubectl get deploy -n $NS` shows it as <FULLNAME>-openrag
CHART_VERSION=<2.3.0 chart version, from the release notes>
VALUES=my-values.yaml      # the values file your release uses
ADMIN_TOKEN=<an admin API token, e.g. AUTH_TOKEN>
PG_POD=openrag-postgresql-0   # the bundled PostgreSQL pod: <postgresql.fullnameOverride>-0
PG_USER=root               # postgresql.auth.username
DB=partitions_for_collection_vdb_test   # POSTGRES_DATABASE; when unset, partitions_for_collection_<VDB_COLLECTION_NAME>
```

Besides the [changes for every deployment](#changes-in-230-for-every-deployment),
the chart changes:

- **Probes.** Readiness moves from `/health_check` to `/ready`, which only 2.3.0
  images serve: upgrade the chart and the images together. Values that set
  `openrag.probes` keep their own paths.
- **KubeRay.** A KubeRay cluster keeps its old pods until they are deleted.
- **vLLM engines.** The embedder and LLM engines are pinned to `v0.30.0-cu129`.
- **Embedder engine.** It now runs with `maxModelLen: 2048` and
  `gpuMemoryUtilization: 0.1`, instead of the model's own maximum length and 0.3.
  If you raised `MAX_MODEL_LEN` or an endpoint's `extra.max_model_len` above
  2048, raise `maxModelLen` with it. Otherwise vLLM refuses the longer requests,
  and OpenRAG logs a warning and falls back to the length vLLM serves: it embeds
  shorter inputs and makes new chunks smaller.
- **Bundled PostgreSQL.** Its own network policy, which let any source reach port
  5432, is off. With `networkPolicy.enabled` (the default), PostgreSQL gets the
  chart's default-deny rules, and clients outside the release's namespace no
  longer reach it.
- **Metrics.** `openrag.metrics.prometheusAnnotations` is on by default. A
  Prometheus that discovers pods by annotation starts scraping `GET /metrics`, and
  gets `403` until its scrape job sends `METRICS_TOKEN`.
- **Logs.** The `<FULLNAME>-logs` volume is no longer mounted, and `LOG_FORMAT`
  defaults to `json`; set `env.config.LOG_FORMAT: text` for the previous format.

### Before the maintenance window

None of this interrupts the running release.

#### Render the new chart offline

This checks your values against the 2.3.0 chart without touching the cluster:
anything that fails here would also fail `helm upgrade`. Pass the same `--set`
flags or secret values your install used, here and in step 4: `-f "$VALUES"`
alone does not carry a `--set postgresql.auth.password=…` given at install time,
and the render then fails on the missing secret.

```bash
helm template "$RELEASE" oci://ghcr.io/linagora/openrag-stack \
  --version "$CHART_VERSION" -n "$NS" -f "$VALUES" > /dev/null
```

The failures an existing release can hit:

- **Secrets** that break the [rules above](#secrets). With the bundled
  PostgreSQL, the chart reads `POSTGRES_PASSWORD` from `postgresql.auth.password`.
  If you change the PostgreSQL password, render with the new value
  (`postgresql.auth.password`, or `env.secrets.POSTGRES_PASSWORD` with an external
  PostgreSQL), and keep the old one: step 4 needs it.
- **`ray.enabled: true` without Ray Serve.** The API must be pointed at the
  cluster with `env.config.RAY_ADDRESS`, even when `env.existingSecret` already
  carries it: the chart cannot read that Secret. The error prints the address.
- **`monitoring.bundled: true`**, new in this chart, needs `env.secrets.METRICS_TOKEN` when the chart
  renders the Secret itself; with `env.existingSecret` or an external provider,
  that Secret must carry it.

If your secrets come from `env.existingSecret` or an external secrets provider, the
chart cannot check them, and OpenRAG does instead, at startup. Check those values
against the same rules before the window.

#### Image tags

If your values pin `openrag.image.tag`, `adminUi.image.tag` or `ray.image.tag`, set
all three to `v2.3.0`, or remove them to take the chart's default. The 2.3.0
chart's readiness probe calls `/ready`, which 2.2.x images do not serve: a 2.2.x
image under the new chart never becomes Ready, and the rollout stops.

If your values contain `milvus.image.all.tag`, remove the override. The 2.3.0
chart defaults to Milvus v3.0.2; a copied image tag takes precedence over that
default.

#### vLLM engine overrides

If your values set `vllm.servingEngineSpec.modelSpec`, that list replaces the
chart's entries entirely, so none of the chart's engine changes reach your
release. In particular an embedder entry copied from an older chart keeps
`tag: latest` and `--task embed`, which current vLLM releases reject. Rebuild your
override from the 2.3.0 chart's `values.yaml`.

The bundled engines run CUDA 12.9 builds: check that the NVIDIA driver on your
GPU nodes supports CUDA 12.9, in NVIDIA's
[CUDA compatibility documentation](https://docs.nvidia.com/deploy/cuda-compatibility/). Rolling a
vLLM engine starts its new pod before stopping the old one, so it needs a free GPU
while it rolls.

#### Run the default-embedder check

With the bundled PostgreSQL (the password file below is the chart's default;
with `postgresql.auth.existingSecret` and a custom key, adjust its name):

```bash
echo "SELECT name FROM model_endpoints WHERE model_type = 'embedder' AND is_default" | \
  kubectl exec -i -n "$NS" "$PG_POD" -- env PGUSER="$PG_USER" PGDATABASE="$DB" \
  sh -c 'PGPASSWORD="$(cat /opt/bitnami/postgresql/secrets/password)" psql'
```

With an external PostgreSQL, run the query with your usual client.

### During the maintenance window

#### 1. Stop traffic and let indexing finish

Stop the clients that upload or chat, then wait until no indexing task is active:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "https://<openrag host>/queue/tasks?task_status=active"
# {"tasks": []}
```

Tasks still running when the pods restart are lost.

#### 2. Back up

These backups are your rollback: step 5 drops the old vector field, and an older
image cannot undo the new PostgreSQL migrations. Take all three now, while
traffic is stopped, so that they match each other:

- **PostgreSQL**, for example:

  ```bash
  kubectl exec -n "$NS" "$PG_POD" -- env PGUSER="$PG_USER" PGDATABASE="$DB" \
    sh -c 'PGPASSWORD="$(cat /opt/bitnami/postgresql/secrets/password)" pg_dump -Fc' > openrag.dump
  ```

  Check that the dump is not empty: this lists its contents.

  ```bash
  kubectl exec -i -n "$NS" "$PG_POD" -- pg_restore -l < openrag.dump | head
  ```

- **Milvus**: its etcd and its object storage (MinIO or your S3 bucket). Stop
  them first, so that the snapshots are one point in time:
  1. Note the replica counts that `kubectl get deploy,statefulset -n "$NS"` shows
     for Milvus, etcd and MinIO.
  2. Scale those to zero.
  3. Snapshot their volumes (or copy your bucket) with your storage's snapshot
     mechanism.
  4. Scale them back to the counts you noted, and wait until their pods are
     Ready.

  OpenRAG 2.2.x keeps running meanwhile; with traffic stopped, it does nothing
  with Milvus.
- **Uploaded files**: snapshot the `<FULLNAME>-data` volume.

#### 3. Plan the Ray restart

Which case applies depends on your values:

- **`ray.enabled: false`** (the default): Ray runs inside the OpenRAG pod and
  restarts with it. Nothing to do.
- **`ray.enabled: true`** (a KubeRay cluster, with or without Ray Serve): KubeRay
  does not recreate Ray pods when the chart changes, so they would keep running
  2.2.x. You will delete them in step 4, which restarts the whole Ray cluster and
  removes the old indexer actors with it.
- **An external Ray cluster** you manage yourself: retire the old indexer
  generation before starting 2.3.0, as described in
  [Retire an old indexer actor generation](/openrag/documentation/deploy_ray_cluster/#retire-an-old-indexer-actor-generation).

#### 4. Upgrade the release

Scale OpenRAG to zero first, so that the old pod does not keep writing while the
new one migrates the PostgreSQL schema. Under Ray Serve the API runs on the Ray
pods, which keep running 2.2.x until you delete them below; with traffic stopped
they stay idle.

```bash
kubectl scale -n "$NS" deploy/"$FULLNAME-openrag" --replicas=0
```

Your values decide what applies the PostgreSQL migrations:

| `postgresProvisioning` | What applies the migrations |
|---|---|
| `migrationJob.enabled: true` | The `pre-upgrade` migration Job, before the pods roll. A failing migration fails `helm upgrade`. With an external PostgreSQL only: [the chart released with OpenRAG 2.3.2 and later](#openrag-232-on-kubernetes-migration-settings-the-chart-refuses) refuses it with `postgresql.enabled`. |
| `runMigrationsInApp: true` (the default), Job off | The new OpenRAG pod, when it starts. Under Ray Serve, the Serve replicas on the Ray pods, once you scale OpenRAG back up. |
| Both off | Nothing: run them by hand after `helm upgrade`, as shown below. [The chart released with OpenRAG 2.3.2 and later](#openrag-232-on-kubernetes-migration-settings-the-chart-refuses) refuses this unless you also set `externalMigrations: true`. |

If you change the PostgreSQL password (see [Secrets](#secrets)), do it now, before
`helm upgrade`:

1. Change it in the database. With the bundled PostgreSQL:

   ```bash
   echo "ALTER ROLE CURRENT_USER WITH PASSWORD '<new password>'" | kubectl exec -i -n "$NS" "$PG_POD" -- \
     env PGPASSWORD='<old password>' psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d postgres
   ```

   With an external PostgreSQL, run the same `ALTER ROLE` with your client.
2. If the migration Job is enabled, make sure it logs in with the new password.
   It runs before Helm updates the release's Secret. With `env.existingSecret`,
   it reads that Secret: update it now. With an external secrets provider,
   update the source. With the Secret the chart renders from your values, the
   Job reads a copy rendered from your new values, so there is nothing to do.

   When you upgrade to chart 0.7.1 (OpenRAG 2.3.1) or earlier, there is no copy:
   the Job reads the release's Secret, so update that one now, rather than
   letting `helm upgrade` do it.
   With an external secrets provider, wait until it has synced. For the Secret
   the chart renders from your values:

   ```bash
   kubectl patch secret -n "$NS" "$FULLNAME-env-secrets" \
     -p '{"stringData":{"POSTGRES_PASSWORD":"<new password>"}}'
   ```

   Your values already carry the new value, from
   [Render the new chart offline](#render-the-new-chart-offline); with
   `postgresql.auth.existingSecret`, update that Secret's password too.

Then upgrade the release. With `ray.enabled: false`:

```bash
helm upgrade "$RELEASE" oci://ghcr.io/linagora/openrag-stack \
  --version "$CHART_VERSION" -n "$NS" -f "$VALUES"
```

If `kubectl get deploy -n "$NS" "$FULLNAME-openrag"` still shows zero replicas
afterwards, scale it back to your usual count.

With `ray.enabled: true`, add `--set openrag.replicas=0`, which keeps OpenRAG from
starting against the 2.2.x Ray pods:

```bash
helm upgrade "$RELEASE" oci://ghcr.io/linagora/openrag-stack \
  --version "$CHART_VERSION" -n "$NS" -f "$VALUES" --set openrag.replicas=0
```

Once `helm upgrade` has returned, delete every Ray pod, head included, so KubeRay
recreates them from the 2.3.0 template (deleting them earlier would bring them
back on 2.2.x). The notes `helm upgrade` prints say to recreate only the workers,
for their metrics port; this upgrade needs the head recreated too. Once they are
Ready, scale OpenRAG up:

```bash
kubectl delete pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster"
kubectl get pod -n "$NS" -l ray.io/cluster="$FULLNAME-raycluster" -w   # until the new pods are Running and Ready
kubectl scale -n "$NS" deploy/"$FULLNAME-openrag" --replicas=<your usual count>
```

`kubectl get raycluster -n "$NS"` prints the cluster's name if you changed
`fullnameOverride`. A wrong name selects no pods, and Ray stays on 2.2.x. A later
`helm upgrade` without `--set openrag.replicas=0` sets the count from your values
again.

If `helm upgrade` fails after you changed the password, do not run a bare
`helm rollback`: it puts the old password back in the Secret the chart renders
from your values, and the database no longer accepts it. Fix the cause and run
`helm upgrade` again, or follow
[Rolling back a Kubernetes upgrade](#rolling-back-a-kubernetes-upgrade).

With both `runMigrationsInApp` and `migrationJob.enabled` off, the new pod starts
without its services and stays unready until the migrations are applied and it
restarts. Run them from it, then restart it:

```bash
kubectl exec -n "$NS" deploy/"$FULLNAME-openrag" -- \
  uv run --no-dev --no-sync python -m services.persistence.migrations.run
kubectl rollout restart -n "$NS" deploy/"$FULLNAME-openrag"
```

Once the PostgreSQL migrations are applied, searches answer `503` with
`VDB_SCHEMA_MIGRATION_REQUIRED` and uploads fail until step 5. OpenRAG 2.3.0 to
2.3.4 report the pod Ready anyway. From 2.3.5 it stays unready until step 5, and
`/ready` reports `checks.milvus: migration_required`.

#### 5. Migrate the Milvus collection

Run the migration from a new OpenRAG pod, which has the image, the
configuration and access to both PostgreSQL and Milvus. Pick one pod and use it
for every command of this step: with several replicas, `kubectl exec deploy/…`
can land on a different pod each time.

```bash
POD=$(kubectl get pod -n "$NS" -l app.kubernetes.io/name=openrag,app.kubernetes.io/instance="$FULLNAME" -o name | head -1)
```

First a dry run, which changes nothing and lists the pending migrations:

```bash
kubectl exec -n "$NS" "$POD" -- \
  uv run --no-dev --no-sync python services/persistence/migrations/milvus/migrate.py --dry-run
```

The dry run prints the collection's current version:

- `2`, normally, for 2.2.1 and 2.2.2.
- `1` means version 2 was never applied (2.2.x only enforced it on uploads), and
  `0` that no migration was: the upgrade then runs the missing versions too.
  Version 2 rebuilds the collection and keeps a backup copy of it, unless
  `hybrid_search` is off; see
  [Milvus migrations — Version 2](/openrag/documentation/milvus_migration/#version-2--case-insensitive-bm25-analyzer).
- `3` means the collection is already migrated, by an earlier run of this step
  (the dry run then says it is already up to date) or by a development build;
  for the latter, see [If you ran a development build](#if-you-ran-a-development-build).

To size the maintenance window, take the number of rows from the dry run's
``Splitting `vector` of '<collection>' (N rows, dim=…)`` line. The tested
collection migrated 13,805 rows in 25 seconds. Assuming the duration grows
linearly with the number of rows:

```text
duration (seconds) ≈ N × 25 / 13,805 ≈ N / 550
```

That is about 5 minutes for 150,000 rows and 30 minutes for 1,000,000. Treat it
as an order of magnitude: it comes from a single run, and the hardware Milvus
runs on and the vector dimension change it.

Check that the plan routes every partition to an embedder field, and review any
`row(s) belong to partitions that do not exist in Postgres` warning: those rows
lose their vector. Then apply it:

```bash
kubectl exec -n "$NS" "$POD" -- \
  uv run --no-dev --no-sync python services/persistence/migrations/milvus/migrate.py
```

While it runs:

- **The pod can stay up**: until the collection reaches version 3, OpenRAG cannot
  index into it.
- **Keep traffic stopped**: deleting a file still reaches Milvus. If the row
  count changes during the copy, the migration stops before dropping the old
  `vector` field.
- **If it fails, run it again.** The original vectors stay in place until the
  last step, but each chunk's metadata is already rewritten, as described below.
- **If your `kubectl exec` session drops** (an idle timeout on the API server or
  on a load balancer in between), the migration may still be running in the pod,
  and nothing stops a second run from overlapping it. Check first, in the same
  pod; no output means it has stopped:

  ```bash
  kubectl exec -n "$NS" "$POD" -- pgrep -af migrate.py
  ```

  Then run the dry run again. If it says the collection is already up to date,
  the migration finished; otherwise, run the migration again.

What the migration does to the data:

- Each chunk's vector moves to the field of the embedder its partition uses.
  Rows of a partition that PostgreSQL does not know are already unreachable,
  and lose their vector.
- On Milvus 3.0.2 and older or unverified builds, copying a chunk's metadata can
  round integers above 2^53; the tested Milvus 3.0.5 build preserves them. The
  copy folds section IDs below 2^53 so each chunk stays linked to its neighbours.
  PostgreSQL keeps each file's original upload metadata.

Details are in
[Milvus migrations — Version 3](/openrag/documentation/milvus_migration/#version-3--one-vector-field-per-embedder).
Searches and uploads recover on their own once it finishes; no restart is needed.

#### 6. Verify

- `GET /ready` returns `200` with `"status": "ready"`, and `checks.embedder` is
  `ok`: the `200` alone does not cover the embedder unless
  `READINESS_REQUIRE_EMBEDDER` is on. The `llm` and `reranker` checks do not
  block readiness: `unavailable` or `timeout` means that endpoint is
  unreachable, `unresolvable` that it is not configured.
- A search on an existing partition returns results, not `503`.
- A chat completion returns sources in the new shape.
- Uploading a small file completes (`GET /queue/tasks?task_status=active` empties again).
- `GET /metrics` answers with `Authorization: Bearer <METRICS_TOKEN>`.

In Attu, the index on a new `vector_<embedder>` field can stay `InProgress`
indefinitely. This is expected: the migration rewrites every row, and Milvus
keeps the old 2.2.x copies without indexing them, so they stay pending. Look at
`indexed_rows` instead, which `describe_index` reports. The index is complete
once it reaches the number of rows the migration copied into that field; the
migration logs both numbers (`N row(s) indexed, M copied`). For example, the
tested collection reported 13,805 indexed rows, with `total_rows` 27,610 and
13,805 pending: complete.
The old copies also take disk and memory until you
[compact the collection](#after-the-upgrade-compact-the-milvus-collection), once
traffic is back.

Then let traffic back in.

#### 7. Clean up

The `<FULLNAME>-logs` volume is no longer mounted. With the default
`persistence.annotations`, the chart keeps it (`helm.sh/resource-policy: keep`),
so delete it once you have kept what you need from it:

```bash
kubectl delete pvc -n "$NS" "$FULLNAME-logs"
```

Logs now go to stderr only; see [Logs with Loki](/openrag/documentation/loki_logs/)
to collect them.

Then [compact the Milvus collection](#after-the-upgrade-compact-the-milvus-collection).

### Rolling back a Kubernetes upgrade

Rolling back the images alone is not enough: 2.2.x starts, but every call fails,
because it does not know the newer PostgreSQL schema and its searches expect the
`vector` field that step 5 dropped. Restore the backup set from step 2 instead,
which is also the only way to recover the chunk metadata step 5 rewrote (rounded
integers, folded section IDs):

1. Scale OpenRAG to zero. With `ray.enabled: true`, also delete the Ray cluster,
   whose pods mount the same Python-packages volume as OpenRAG:
   `kubectl delete raycluster -n "$NS" "$FULLNAME-raycluster"` (the rollback
   recreates it). With an external Ray cluster, retire the 2.3.0 indexer
   generation, as in
   [Retire an old indexer actor generation](/openrag/documentation/deploy_ray_cluster/#retire-an-old-indexer-actor-generation).
2. Restore the backup set from step 2:
   - PostgreSQL: empty its schema, then restore the dump. `pg_restore --clean`
     alone fails here: the constraints 2.3.0 added and changed stop the tables in
     the dump from being dropped. With the bundled PostgreSQL, where `<password>`
     is the one the database has now (the new one if you changed it in upgrade
     step 4):

     ```bash
     echo "DROP SCHEMA public CASCADE; CREATE SCHEMA public; GRANT USAGE ON SCHEMA public TO PUBLIC;" | kubectl exec -i -n "$NS" "$PG_POD" -- \
       env PGPASSWORD='<password>' psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$DB"
     kubectl exec -i -n "$NS" "$PG_POD" -- \
       env PGPASSWORD='<password>' pg_restore --no-owner --exit-on-error -U "$PG_USER" -d "$DB" < openrag.dump
     ```

     With an external PostgreSQL, do the same with your client, as the database's
     owner.
   - Milvus: scale Milvus, etcd and MinIO to zero, restore their volumes (or your
     bucket) from the snapshots, then scale them back.
   - Uploaded files: restore the `<FULLNAME>-data` volume.
3. If you changed the PostgreSQL password in [upgrade step 4](#4-upgrade-the-release),
   set the old one back: a `pg_dump` of one database holds no role passwords, so
   the restore keeps the new one. With the bundled PostgreSQL:

   ```bash
   echo "ALTER ROLE CURRENT_USER WITH PASSWORD '<old password>'" | kubectl exec -i -n "$NS" "$PG_POD" -- \
     env PGPASSWORD='<new password>' psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d postgres
   ```

   With an external PostgreSQL, use your client. `helm rollback` puts the old
   value back in the Secret the chart renders from your values; in an
   `env.existingSecret`, a `postgresql.auth.existingSecret` or at your secrets
   provider, put it back yourself.
4. Delete the `<FULLNAME>-venv` PVC, which holds the Python packages 2.3.0
   installed, and wait until `kubectl get pvc -n "$NS"` no longer lists it. The
   rollback recreates it empty, and 2.2.x installs its own at startup.
5. `helm rollback "$RELEASE" <previous revision> -n "$NS"`. `helm history "$RELEASE" -n "$NS"`
   lists the revisions: roll back to the last one before the 2.3.0 upgrade.

## 2.2.x to 2.3.0 with Docker Compose

This section upgrades a deployment started from `infra/compose` in a checkout of
this repository. Run the commands from `infra/compose`, after setting these
variables to match how you start the stack:

```bash
# bash; in zsh, see the note at the top of this page
DC="docker compose"   # add -p <project>, your -f overlays, and --profile cpu on a CPU host
SVC=openrag           # openrag-cpu on a CPU host
PG_USER=root          # POSTGRES_USER
DB=partitions_for_collection_vdb_test   # POSTGRES_DATABASE; when unset, partitions_for_collection_<VDB_COLLECTION_NAME>
```

Besides the [changes for every deployment](#changes-in-230-for-every-deployment),
the Compose files change:

- **vLLM** moves to `v0.30.0`. The GPU image is a CUDA 13 build, which needs an
  NVIDIA driver 580 or newer on the host. The CPU embedder now uses the official
  `vllm/vllm-openai-cpu` image instead of one built from `extern/vllm`.
- **The default embedder model** is `Qwen/Qwen3-Embedding-0.6B` instead of
  `jinaai/jina-embeddings-v3`.
- **Logs.** The `logs` directory is no longer mounted; `docker compose logs`
  shows them.

### Before the maintenance window

#### Check the host

On GPU hosts that run the bundled vLLM, the driver must be 580 or newer, or the
bundled vLLM containers do not start. Update it before upgrading:

```bash
nvidia-smi --query-gpu=driver_version --format=csv,noheader
```

If you run the monitoring overlay, the 2.3.0 overlay needs Docker Compose 2.23.1
or newer:

```bash
docker compose version --short
```

#### Update `.env`

Your `.env` is not tracked, so checking out 2.3.0 keeps it. Copy it aside first,
outside the repository: the rollback needs it, and a copy inside the checkout is
not git-ignored, so it could be committed with your secrets.

```bash
cp .env ~/openrag-2.2.x.env
```

Then compare it with the 2.3.0 `infra/compose/.env.example` and change:

- **Secrets** that break the [rules above](#secrets). The 2.2.x `.env.example`
  shipped example values for `AUTH_TOKEN`, `POSTGRES_PASSWORD`, `MINIO_ACCESS_KEY`,
  `MINIO_SECRET_KEY` and `CHAINLIT_AUTH_SECRET`; OpenRAG 2.3.0 refuses them.
  - `POSTGRES_PASSWORD`: put the new value in `.env` now; step 4 changes it in
    the database. Until step 4, do not run `$DC up`: it would start OpenRAG with
    a password the database does not accept yet.
  - `MINIO_ACCESS_KEY` and `MINIO_SECRET_KEY`: change them in `.env` only. MinIO
    and Milvus both read them from there, and the upgrade restarts both
    together.
- **`EMBEDDER_MODEL_NAME`.** Its default is now `Qwen/Qwen3-Embedding-0.6B`, and it
  is the only variable the bundled vLLM reads to pick its model. If your `.env`
  does not set it, set it to the model your data was indexed with:
  `jinaai/jina-embeddings-v3`, unless you chose another. If you also set the
  legacy `EMBEDDING_MODEL`, give it the same value. Otherwise vLLM serves Qwen
  while OpenRAG still asks for your old model: every embedding call fails, and
  `/ready` reports `checks.embedder: unavailable`. See the
  [`EMBEDDER_MODEL_NAME` row](/openrag/documentation/env_vars/).
- **`RERANKER_EXTRA_ARGS`**, if you set `RERANKER_PROVIDER=openai` with the
  `Alibaba-NLP/gte-multilingual-reranker-base` model. The bundled vLLM reranker
  now needs the `--hf-overrides` line that the 2.3.0 `.env.example` ships
  commented out: uncomment it in your `.env`.
- **`METRICS_TOKEN`**, if you scrape `GET /metrics` or run the monitoring overlay.
  The overlay needs both `METRICS_TOKEN` and `GRAFANA_ADMIN_PASSWORD` in `.env`:
  without them, every `$DC` command that includes the overlay fails, `down`
  included.

#### Run the default-embedder check

```bash
$DC exec rdb psql -U "$PG_USER" -d "$DB" -c \
  "SELECT name FROM model_endpoints WHERE model_type = 'embedder' AND is_default"
```

### During the maintenance window

#### 1. Stop traffic and let indexing finish

Stop the clients that upload or chat, then wait until no indexing task is active:

```bash
curl -s -H "Authorization: Bearer <AUTH_TOKEN>" \
  "http://localhost:<APP_PORT>/queue/tasks?task_status=active"
# {"tasks": []}
```

Ray runs inside the `openrag` container: tasks still running when it stops are
lost.

#### 2. Stop the stack and back up

```bash
$DC down
```

`down` keeps the data, which lives in bind-mounted directories. Copy all three
now, so that they match each other, preserving ownership (for example with
`sudo cp -a`):

- PostgreSQL: `DB_VOLUME` (`db/` at the repository root by default);
- Milvus, etcd and MinIO: `MILVUS_VOLUME_DIRECTORY` (`infra/compose/milvus/volumes/`
  by default; a relative value is resolved from `infra/compose/milvus/`);
- uploaded files: `DATA_VOLUME` (`data/` at the repository root by default).

If you run Milvus with named volumes (`MILVUS_COMPOSE=milvus/milvus.named-volumes.yaml`),
back those volumes up instead. [Backup and restore](/openrag/documentation/backup_restore/)
also exports individual partitions.

#### 3. Check out 2.3.0

```bash
git fetch --tags
git checkout v2.3.0
$DC pull
```

`pull` fetches the released images. If you build them yourself, add `--build` to
the `up` and `run` commands below instead.

#### 4. Start 2.3.0 to apply the PostgreSQL migrations

If you changed `POSTGRES_PASSWORD`, start PostgreSQL alone and change the role's
password first:

```bash
$DC up -d rdb
until $DC exec rdb pg_isready -q; do sleep 1; done   # if it keeps waiting, check `$DC ps rdb`
$DC exec rdb psql -U "$PG_USER" -d postgres \
  -c "ALTER ROLE CURRENT_USER WITH PASSWORD '<new password>'"
```

Start the stack. OpenRAG applies the PostgreSQL migrations when it starts, and
the Milvus migration needs them:

```bash
$DC up -d
$DC logs -f "$SVC"   # until it logs "Startup: complete"; Ctrl-C stops following
```

`Startup: complete` is logged even when startup failed. If
`ServiceContainer.initialize failed` appears before it, stop here and read the
error logged with it: a PostgreSQL migration may have failed, for example on the
[default embedder](#check-the-default-embedder).

Otherwise, stop OpenRAG, leaving PostgreSQL and Milvus running. Until the next
step, searches would answer `503` with `VDB_SCHEMA_MIGRATION_REQUIRED` anyway:

```bash
$DC stop "$SVC"
```

#### 5. Run the Milvus migration

The 2.3.0 image cannot run a command through its entrypoint, so the commands
below bypass it and run as the image's app user (`--user`) rather than as root,
with the entrypoint's `umask 002`: run as root, or with the default umask, `uv`
leaves files in the `openrag_venv` volume that another image's user cannot
replace, and the next start with that image fails with `Permission denied` while
syncing it.

A dry run first, which changes nothing and lists the pending migrations:

```bash
APP_UID=$($DC run --no-deps --rm -T --entrypoint printenv "$SVC" APP_UID)
$DC run --no-deps --rm --entrypoint sh --user "$APP_UID:0" "$SVC" -c \
  'umask 002 && exec uv run --no-dev python services/persistence/migrations/milvus/migrate.py --dry-run'
```

The dry run prints the collection's current version:

- `2`, normally, for 2.2.1 and 2.2.2.
- `1` means version 2 was never applied (2.2.x only enforced it on uploads), and
  `0` that no migration was: the upgrade then runs the missing versions too.
  Version 2 rebuilds the collection and keeps a backup copy of it, unless
  `hybrid_search` is off; see
  [Milvus migrations — Version 2](/openrag/documentation/milvus_migration/#version-2--case-insensitive-bm25-analyzer).
- `3` means the collection is already migrated, by an earlier run of this step
  (the dry run then says it is already up to date) or by a development build;
  for the latter, see [If you ran a development build](#if-you-ran-a-development-build).

To size the maintenance window, take the number of rows from the dry run's
``Splitting `vector` of '<collection>' (N rows, dim=…)`` line. The tested
collection migrated 13,805 rows in 25 seconds. Assuming the duration grows
linearly with the number of rows:

```text
duration (seconds) ≈ N × 25 / 13,805 ≈ N / 550
```

That is about 5 minutes for 150,000 rows and 30 minutes for 1,000,000. Treat it
as an order of magnitude: it comes from a single run, and the hardware Milvus
runs on and the vector dimension change it.

Check that the plan routes every partition to an embedder field, and review any
`row(s) belong to partitions that do not exist in Postgres` warning: those rows
lose their vector. Then apply it:

```bash
$DC run --no-deps --rm --entrypoint sh --user "$APP_UID:0" "$SVC" -c \
  'umask 002 && exec uv run --no-dev python services/persistence/migrations/milvus/migrate.py'
```

A failed run can be run again: until its last step drops the old `vector` field,
the original vectors stay in place.

What the migration does to the data:

- Each chunk's vector moves to the field of the embedder its partition uses.
  Rows of a partition that PostgreSQL does not know are already unreachable,
  and lose their vector.
- On Milvus 3.0.2 and older or unverified builds, copying a chunk's metadata can
  round integers above 2^53; the tested Milvus 3.0.5 build preserves them. The
  copy folds section IDs below 2^53 so each chunk stays linked to its neighbours.
  PostgreSQL keeps each file's original upload metadata.

Details are in
[Milvus migrations — Version 3](/openrag/documentation/milvus_migration/#version-3--one-vector-field-per-embedder).

#### 6. Start OpenRAG and verify

```bash
$DC up -d
```

- `GET /ready` returns `200` with `"status": "ready"`, and `checks.embedder` is
  `ok`: the `200` alone does not cover the embedder unless
  `READINESS_REQUIRE_EMBEDDER` is on. The `llm` and `reranker` checks do not
  block readiness: `unavailable` or `timeout` means that endpoint is
  unreachable, `unresolvable` that it is not configured.
- A search on an existing partition returns results, not `503`.
- A chat completion returns sources in the new shape.
- Uploading a small file completes.
- `GET /metrics` answers with `Authorization: Bearer <METRICS_TOKEN>`.

In Attu, the index on a new `vector_<embedder>` field can stay `InProgress`
indefinitely. This is expected: the migration rewrites every row, and Milvus
keeps the old 2.2.x copies without indexing them, so they stay pending. Look at
`indexed_rows` instead, which `describe_index` reports. The index is complete
once it reaches the number of rows the migration copied into that field; the
migration logs both numbers (`N row(s) indexed, M copied`). For example, the
tested collection reported 13,805 indexed rows, with `total_rows` 27,610 and
13,805 pending: complete.
The old copies also take disk and memory until you
[compact the collection](#after-the-upgrade-compact-the-milvus-collection), once
traffic is back.

Then let traffic back in.

#### 7. Remove what is no longer used

- The `logs/` directory at the repository root (`LOG_VOLUME`), once you have kept
  what you need from it.
- On a CPU host, once you no longer need to roll back, the locally built
  `openrag-vllm-openai-cpu` image: `docker image rm openrag-vllm-openai-cpu`. A
  rollback to 2.2.x would otherwise rebuild it from `extern/vllm`.
- The old copies of the Milvus rows:
  [compact the collection](#after-the-upgrade-compact-the-milvus-collection).

### Rolling back a Compose upgrade

Rolling back the checkout alone is not enough: 2.2.x starts, but every call fails,
because it does not know the newer PostgreSQL schema and its searches expect the
`vector` field that step 5 dropped. Either way below also removes the
`openrag_venv` volume, which holds the Python packages 2.3.0 installed; 2.2.x
installs its own at startup. Its name is `<project>_openrag_venv`, where the
project is `compose` unless you set one (`docker volume ls` lists it).

**From the backups of step 2:**

1. `$DC down`.
2. Restore the directories copied in step 2: remove each current directory first,
   then copy the backup back with `sudo cp -a`. Copying over a directory that
   still exists merges the two, which corrupts PostgreSQL and etcd. Then remove
   the `openrag_venv` volume: `docker volume rm <project>_openrag_venv`.
3. `git checkout` the version you ran before, restore the `.env` you copied aside
   (`cp ~/openrag-2.2.x.env .env`), and `$DC up -d`.

**Without the backups**, by undoing the migrations with 2.3.0 still checked out.
Before you start, make sure **all** of the following hold. Some of them are only
checked by the PostgreSQL downgrade, which runs after the Milvus one: if it
refuses then, Milvus is back at version 2 while PostgreSQL is still at 2.3.0,
and neither version runs on that.

- `POSTGRES_DATABASE` is unset or equal to
  `partitions_for_collection_<VDB_COLLECTION_NAME>`: the Alembic command only
  targets that database.
- The Milvus migration of step 5 completed: its dry run says the collection is up
  to date. A failed run stops at version 2 with the new fields already added and
  the metadata rewritten, and the downgrade then does nothing. Run the migration
  again to completion first, or roll back from the backups.
- No workspace ID is shared by two partitions: 2.3.0 allows it, and the
  PostgreSQL downgrade refuses it. This query must return no row:
  `$DC exec rdb psql -U "$PG_USER" -d "$DB" -c "SELECT workspace_id FROM workspaces GROUP BY workspace_id HAVING COUNT(*) > 1"`
- Every embedder field in use has the same dimension.
- Every partition holding files still resolves, through PostgreSQL, to an
  embedder field: no embedder deleted and no default changed since the upgrade.
- The collection has fewer than 10 vector fields, since the downgrade adds
  `vector` back.

Run the commands below in this order: the Milvus downgrade reads the PostgreSQL
schema that `alembic downgrade` removes. The first one, a dry run, checks the
dimensions, the routing and the number of vector fields without changing
anything; the workspace check above is yours to run. `b9c0d1e2f3a4` is the last
PostgreSQL revision of 2.2.1 and 2.2.2:

```bash
$DC stop "$SVC"
$DC run --no-deps --rm --entrypoint "" "$SVC" \
  uv run --no-dev python services/persistence/migrations/milvus/migrate.py --downgrade --target 2 --dry-run
$DC run --no-deps --rm --entrypoint "" "$SVC" \
  uv run --no-dev python services/persistence/migrations/milvus/migrate.py --downgrade --target 2
$DC run --no-deps --rm --entrypoint "" "$SVC" \
  uv run --no-dev alembic -c /app/openrag/services/persistence/migrations/alembic/alembic.ini downgrade b9c0d1e2f3a4
$DC down
docker volume rm <project>_openrag_venv
```

Then `git checkout` the version you ran before, restore the `.env` you copied
aside (`cp ~/openrag-2.2.x.env .env`), and `$DC up -d`. If you changed `POSTGRES_PASSWORD` in step 4, edit the
restored `.env` to use the new password: the database still has it.
Files indexed after the upgrade are kept. The chunk metadata the upgrade
rewrote is not restored: integers above 2^53 stay rounded and section IDs stay
folded. To recover it, roll back from the backups instead.

## After the upgrade: compact the Milvus collection

Run this once on Kubernetes or Docker Compose, after the upgrade, at a quiet
time. Searches and uploads keep working while it runs.

The version 3 migration rewrites every chunk, and Milvus keeps the old 2.2.x
copies, marked deleted. Searches skip them, so answers are correct, but Milvus
does not remove them on its own:

- the collection holds about twice as many rows as it serves, on disk and in
  query-node memory;
- the old segments keep the data of the dropped `vector` field;
- the index on the `vector_<embedder>` field stays `InProgress`.

A plain compaction does not remove them. The old segments have no value for the
new field, so Milvus never builds its index on them, and by default
(`dataCoord.compaction.indexBasedCompaction`) Milvus only compacts segments whose
indexes are built. Turn that setting off for one compaction, then back on.
Milvus reads it from etcd, under `<etcd.rootPath>/config/`, without a
restart.

Set these variables, with the block for your deployment only: both set `RUN`,
`ETCD` and `CONFIG`.

With Docker Compose, from `infra/compose`:

```bash
# bash; in zsh, see the note at the top of this page
DC="docker compose"   # add -p <project>, your -f overlays, and --profile cpu on a CPU host
SVC=openrag           # openrag-cpu on a CPU host
RUN="$DC exec $SVC"
ETCD="$DC exec -T etcd etcdctl"
CONFIG=by-dev/config  # <Milvus's etcd.rootPath>/config; the root path is by-dev unless you changed it
```

On Kubernetes:

```bash
NS=openrag            # the release namespace
FULLNAME=openrag      # fullnameOverride; `kubectl get deploy -n $NS` shows it as <FULLNAME>-openrag
ETCD_POD=<etcd pod>   # one of the etcd pods Milvus uses; `kubectl get pod -n $NS | grep etcd` lists them
RUN="kubectl exec -n $NS deploy/$FULLNAME-openrag --"
ETCD="kubectl exec -n $NS $ETCD_POD -- etcdctl"
CONFIG=by-dev/config  # <Milvus's etcd.rootPath>/config; the root path is by-dev unless you changed it
```

And this check, which reads the collection from OpenRAG's configuration:

```bash
CHECK='
from core.config import load_config
from pymilvus import MilvusClient
vdb = load_config().vectordb
name = vdb.collection_name
c = MilvusClient(uri=f"http://{vdb.host}:{vdb.port}")
print("live rows:", c.query(name, filter="", output_fields=["count(*)"])[0]["count(*)"])
s = c.get_collection_stats(name)
print("physical rows:", s["row_count"])
print("current-schema segments:", s.get("schema_version_consistent_segments"), "/", s.get("schema_version_total_segments"))
for field in c.describe_collection(name)["fields"]:
    if field["name"].startswith("vector_"):
        for idx in c.list_indexes(name, field_name=field["name"]):
            i = c.describe_index(name, idx)
            print("index", idx, i["state"], "pending", i["pending_index_rows"])
'
```

1. Run the check and keep its output:

   ```bash
   $RUN uv run --no-dev --no-sync python -c "$CHECK"
   ```

   Right after the migration, `physical rows` is about twice `live rows`, and the
   index is `InProgress`. If `physical rows` is already close to `live rows`,
   with the index `Finished`, there is nothing to do.
2. List the overrides of this setting already in etcd:

   ```bash
   KEY=$CONFIG/datacoord.compaction.indexbasedcompaction
   $ETCD get --prefix "$CONFIG/" --keys-only | grep -i indexbasedcompaction
   ```

   Milvus accepts the same setting under several spellings of its key. If this
   prints a key other than `$KEY`, stop and ask whoever set it: step 4 restores
   only `$KEY`, so the procedure would leave both in place. Otherwise, save the
   current value of `$KEY`, then turn index-based compaction off:

   ```bash
   PREVIOUS=$($ETCD get "$KEY" --print-value-only)
   echo "previous value: ${PREVIOUS:-none}"
   $ETCD put "$KEY" false
   ```

   Note the previous value: step 4 needs it if you run it from another shell.
3. Compact the collection:

   ```bash
   $RUN uv run --no-dev --no-sync python -c '
   import sys, time
   from core.config import load_config
   from pymilvus import MilvusClient
   TIMEOUT = 3600  # seconds; raise it for a large collection
   vdb = load_config().vectordb
   c = MilvusClient(uri=f"http://{vdb.host}:{vdb.port}")
   deadline = time.monotonic() + TIMEOUT
   def left():  # each call to Milvus may wait only until the deadline
       seconds = deadline - time.monotonic()
       if seconds <= 0:
           sys.exit(f"compaction: still executing after {TIMEOUT} s")
       return seconds
   job = c.compact(vdb.collection_name, timeout=left())
   print("job", job, flush=True)
   while (state := c.get_compaction_state(job, timeout=left())) != "Completed":
       if state != "Executing":
           sys.exit(f"compaction {job}: unexpected state {state}")
       print(state, flush=True)
       time.sleep(min(15, left()))
   print("done")
   '
   ```

   It prints the job ID, then `Executing` every 15 seconds while the job runs.
   It prints `done` once Milvus reports the job `Completed`, and stops with an
   error on any state other than `Executing`, such as `UndefiedState`, or when
   the job, or a call to Milvus that does not answer, outlasts `TIMEOUT`. Go to
   step 4 either way. After a timeout, the compaction keeps running in Milvus.
   `Completed` only means that no task of the job is still running (Milvus also
   reports it for a job ID it does not know): step 5 checks what the compaction
   did.
4. Restore the previous value, even if step 3 failed:

   ```bash
   if [ -n "$PREVIOUS" ]; then $ETCD put "$KEY" "$PREVIOUS"; else $ETCD del "$KEY"; fi
   $ETCD get --prefix "$CONFIG/" | grep -i -A1 indexbasedcompaction
   ```

   The `get` prints the previous key and value, or nothing if there was none.

5. Wait a minute, then run the check again. The compaction worked when
   `physical rows` is close to `live rows`, the two segment counts are equal,
   and the index is `Finished` with `pending 0`; the index can take a few more
   minutes. `live rows` must not drop. It can be slightly higher than
   `physical rows` while new uploads are still in memory.

   If `physical rows` has barely changed, Milvus did not apply the setting: turn
   it off again with `$ETCD put "$KEY" false` alone, not all of step 2, which
   would save `false` as the previous value. Then restart Milvus
   (`$DC restart milvus`, or on Kubernetes the Milvus coordinator that
   `kubectl get deploy -n "$NS" | grep milvus` lists), wait until it is ready,
   and repeat steps 3 to 5.

Milvus deletes the old files from its object storage after
`dataCoord.gc.dropTolerance`, 3 hours by default, so the disk space comes back a
few hours later. With Docker Compose, `$DC exec -T minio du -sh /minio_data`
shows how much MinIO holds. Do not delete files from MinIO or the bucket
yourself.

On one deployment, this brought 291,628 physical rows down to 144,474 for
144,683 live rows, with the index `Finished` and 0 pending.
