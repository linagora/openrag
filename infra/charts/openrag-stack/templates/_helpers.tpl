{{/*
Expand the name of the chart.
*/}}
{{- define "openrag-stack.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "openrag-stack.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "openrag-stack.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "openrag-stack.labels" -}}
helm.sh/chart: {{ include "openrag-stack.chart" . }}
{{ include "openrag-stack.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "openrag-stack.selectorLabels" -}}
app.kubernetes.io/name: {{ include "openrag-stack.name" . }}
app.kubernetes.io/instance: {{ include "openrag-stack.fullname" . }}
{{- end }}

{{/*
Component-scoped selector labels. app.kubernetes.io/name identifies the
specific workload ("openrag", "admin-ui", "reranker", ...) instead of the
umbrella chart name, so e.g. `kubectl get pods -l app.kubernetes.io/name=admin-ui`
targets one component — every workload template should use this (and
"componentLabels" below) instead of hand-rolling its own label block.
Usage: {{ include "openrag-stack.componentSelectorLabels" (dict "component" "openrag" "context" $) }}
*/}}
{{- define "openrag-stack.componentSelectorLabels" -}}
app.kubernetes.io/name: {{ .component }}
app.kubernetes.io/instance: {{ include "openrag-stack.fullname" .context }}
{{- end }}

{{/*
Component-scoped common labels (componentSelectorLabels plus chart/version/managed-by).
Usage: {{ include "openrag-stack.componentLabels" (dict "component" "openrag" "context" $) }}
*/}}
{{- define "openrag-stack.componentLabels" -}}
helm.sh/chart: {{ include "openrag-stack.chart" .context }}
{{ include "openrag-stack.componentSelectorLabels" . }}
{{- if .context.Chart.AppVersion }}
app.kubernetes.io/version: {{ .context.Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .context.Release.Service }}
{{- end }}

{{/*
Environment secret name used by all consumers.
When env.existingSecret is set, that name is returned directly.
*/}}
{{- define "openrag-stack.secretName" -}}
{{- if .Values.env.existingSecret }}
{{- .Values.env.existingSecret }}
{{- else }}
{{- printf "%s-env-secrets" (include "openrag-stack.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}

{{/*
Names of the env ConfigMap and Secret the migration hook reads: copies created
as hooks themselves, since a pre-install hook runs before the release's own
resources exist. An env.existingSecret is created before the install, so the
hook reads it directly.

The fullname is cut before the suffix, not after: cut after, a 62-character
fullname would give the copy the same name as the app's Secret, and the copy's
hook-delete-policy would then delete the app's Secret. Cutting before still
collides for a fullname ending in "-migration" whose cut lands on or just after
its "-" (58 or 59 characters for the ConfigMap, 50 or 51 for the Secret), so
the helpers refuse that case.
*/}}
{{- define "openrag-stack.migrationConfigMapName" -}}
{{- $name := printf "%s-migration-env" (include "openrag-stack.fullname" . | trunc 49 | trimSuffix "-") }}
{{- if eq $name (printf "%s-env" (include "openrag-stack.fullname" .)) }}
{{- fail (printf "the migration Job's ConfigMap copy would be named %q, like the app's ConfigMap, and deleting the copy would delete it; change the release name or fullnameOverride" $name) }}
{{- end }}
{{- $name }}
{{- end }}

{{- define "openrag-stack.migrationSecretName" -}}
{{- if .Values.env.existingSecret }}
{{- .Values.env.existingSecret }}
{{- else }}
{{- $name := printf "%s-migration-env-secrets" (include "openrag-stack.fullname" . | trunc 41 | trimSuffix "-") }}
{{- if eq $name (include "openrag-stack.secretName" .) }}
{{- fail (printf "the migration Job's Secret copy would be named %q, like the app's Secret, and deleting the copy would delete it; change the release name or fullnameOverride" $name) }}
{{- end }}
{{- $name }}
{{- end }}
{{- end }}

{{/*
Refuse an env.config or env.secrets entry for a boolean POSTGRES_* key the chart
derives from a postgresProvisioning setting.

- The setting must be a spelling the app accepts, since it is rendered into the
  key.
- The key is read as the app reads it (_coerce in core/config/loader.py): blank
  means unset, which the app reads as true (both keys default to true in
  conf/config.yaml); true/1/yes and false/0/no in any case, with no trimming;
  anything else stops the app at startup, so the chart refuses it.
- env.config.<key> replaces the value derived from the setting, so the two can
  disagree without a word. So does env.secrets.<key>: the pods read the env
  Secret after the ConfigMap, so its value wins. The chart can read it only
  when it renders the Secret itself, not from env.existingSecret or a secrets
  operator.

Usage: {{ include "openrag-stack.validateProvisionedEnvKey" (dict "root" . "key" "POSTGRES_RUN_MIGRATIONS" "setting" "runMigrationsInApp") }}
*/}}
{{- define "openrag-stack.validateProvisionedEnvKey" -}}
{{- $root := .root }}
{{- $key := .key }}
{{- $setting := .setting }}
{{- $truthy := list "true" "1" "yes" }}
{{- $falsy := list "false" "0" "no" }}
{{- $settingRaw := index $root.Values.postgresProvisioning $setting }}
{{- $settingValue := printf "%v" $settingRaw | lower }}
{{- if not (has $settingValue (concat $truthy $falsy)) }}
{{- fail (printf "postgresProvisioning.%s is %q; set it to true or false." $setting (printf "%v" $settingRaw)) }}
{{- end }}
{{- $enabled := has $settingValue $truthy }}
{{- /* hasKey, not `default`: to `default`, a boolean false is empty. A key
   removed from env.config is unset in the ConfigMap, which the app reads as
   true, as it reads a blank. */}}
{{- $configValue := "" }}
{{- if hasKey $root.Values.env.config $key }}
{{- $configValue = index $root.Values.env.config $key }}
{{- end }}
{{- $sources := list (list "env.config" $configValue) }}
{{- $secrets := $root.Values.env.secrets | default dict }}
{{- if and (not $root.Values.env.existingSecret) (eq ($root.Values.env.secretsProvider.type | default "values") "values") (hasKey $secrets $key) }}
{{- $sources = append $sources (list "env.secrets" (index $secrets $key)) }}
{{- end }}
{{- range $sources }}
{{- $source := index . 0 }}
{{- $value := tpl (printf "%v" (index . 1)) $root }}
{{- $appEnabled := true }}
{{- if $value }}
{{- if not (has (lower $value) (concat $truthy $falsy)) }}
{{- fail (printf "%s.%s is %q, which the app rejects at startup. Remove it from %s and set postgresProvisioning.%s instead." $source $key $value $source $setting) }}
{{- end }}
{{- $appEnabled = has (lower $value) $truthy }}
{{- end }}
{{- if ne $appEnabled $enabled }}
{{- fail (printf "%s.%s is %q, which the app reads as %v (blank or unset reads as true), but postgresProvisioning.%s is %v, and this value replaces it. Set postgresProvisioning.%s and remove %s from %s." $source $key $value $appEnabled $setting $settingRaw $setting $key $source) }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Refuse migration settings that leave the schema to chance. Alembic is the only
thing that creates the schema, either in the app at startup
(POSTGRES_RUN_MIGRATIONS, from postgresProvisioning.runMigrationsInApp) or in
the migration Job.

- POSTGRES_RUN_MIGRATIONS and POSTGRES_AUTO_CREATE_DB must agree with the
  settings they are rendered from (see validateProvisionedEnvKey).
- With migrations off in the app and no Job, nothing applies them: the app
  starts without its services and answers 503 until someone does. That is a
  supported setup only when the operator says so with
  postgresProvisioning.externalMigrations.
- The Job is for an external PostgreSQL: it runs before Helm creates the
  bundled one, so on a first install it cannot reach it.
*/}}
{{- define "openrag-stack.validateMigrationSettings" -}}
{{- include "openrag-stack.validateProvisionedEnvKey" (dict "root" . "key" "POSTGRES_RUN_MIGRATIONS" "setting" "runMigrationsInApp") }}
{{- include "openrag-stack.validateProvisionedEnvKey" (dict "root" . "key" "POSTGRES_AUTO_CREATE_DB" "setting" "autoCreateDatabase") }}
{{- $truthy := list "true" "1" "yes" }}
{{- $inApp := has (printf "%v" .Values.postgresProvisioning.runMigrationsInApp | lower) $truthy }}
{{- /* Compared as a string: under --set-string, "false" is a non-empty string, which a template reads as true. Same spellings as runMigrationsInApp. */}}
{{- $external := has (toString .Values.postgresProvisioning.externalMigrations | lower) $truthy }}
{{- if not (or $inApp .Values.postgresProvisioning.migrationJob.enabled $external) }}
{{- fail "postgresProvisioning.runMigrationsInApp and postgresProvisioning.migrationJob.enabled are both false, so nothing applies the PostgreSQL migrations: the app would start without its services and answer 503. Enable one of them, or set postgresProvisioning.externalMigrations: true if you apply them yourself." }}
{{- end }}
{{- if and .Values.postgresProvisioning.migrationJob.enabled .Values.postgresql.enabled }}
{{- fail "postgresProvisioning.migrationJob is for an external PostgreSQL: it runs before Helm creates the bundled one (postgresql.enabled), so it cannot reach it on a first install. With the bundled PostgreSQL, turn the Job off and let the app apply the migrations (postgresProvisioning.runMigrationsInApp: true)." }}
{{- end }}
{{- end }}

{{/*
Merge a component's security context override (e.g. just runAsUser/runAsGroup/
fsGroup, tuned to that component's own Dockerfile) on top of a shared default
from values.yaml's top-level `security` block — component keys win on
conflicts, everything else is inherited from the default.
Deliberately NOT Sprig's `merge` (mergo): mergo treats a zero value (false, 0,
"") as "unset" and overwrites it with the default, so an explicit
`allowPrivilegeEscalation: false` override would be silently discarded the
day the shared default becomes `true`. This does a presence-based (hasKey)
shallow merge instead, so an explicitly-set false/0/"" always wins.
Usage: {{ include "openrag-stack.mergeSecurityContext" (dict "component" .Values.ray.podSecurityContext "default" .Values.security.podSecurityContext) }}
*/}}
{{- define "openrag-stack.mergeSecurityContext" -}}
{{- $result := deepCopy .component -}}
{{- range $key, $value := .default -}}
{{- if not (hasKey $result $key) -}}
{{- $_ := set $result $key $value -}}
{{- end -}}
{{- end -}}
{{- $result | toYaml -}}
{{- end }}

{{/*
Component override for a single boolean/scalar security field (e.g.
automountServiceAccountToken): uses the component's own value only if the key
is explicitly present, otherwise falls back to the shared default. A plain
`| default` would treat an explicit `false` override as empty and silently
fall back anyway — this checks presence (hasKey) instead of truthiness.
Usage: {{ include "openrag-stack.securityFieldOverride" (dict "component" .Values.ray "key" "automountServiceAccountToken" "default" .Values.security.automountServiceAccountToken) }}
*/}}
{{- define "openrag-stack.securityFieldOverride" -}}
{{- if hasKey .component .key -}}
{{- get .component .key -}}
{{- else -}}
{{- .default -}}
{{- end -}}
{{- end }}

{{/*
Render an OpenRAG container probe. Ray Serve exposes the HTTP application from
the Ray head rather than from the OpenRAG driver pod, so Kubernetes must run
the request inside the container where cluster DNS can resolve the head
Service. Timing and threshold settings continue to come from openrag.probes.
*/}}
{{- define "openrag-stack.openragProbe" -}}
{{- $probe := deepCopy .probe -}}
{{- if .rayServe -}}
{{- $_ := unset $probe "httpGet" -}}
{{- $_ := unset $probe "tcpSocket" -}}
{{- $_ := unset $probe "grpc" -}}
{{- $host := printf "%s-raycluster-head-svc" (include "openrag-stack.fullname" .context) -}}
{{- $url := printf "http://%s:80%s" $host .path -}}
{{- $_ := set $probe "exec" (dict "command" (list "curl" "--fail" "--silent" "--show-error" $url)) -}}
{{- end -}}
{{- $probe | toYaml -}}
{{- end }}

{{/*
"true" when the API is served by Ray Serve replicas behind the RayCluster head
Service (port ray-serve) rather than by uvicorn on the openrag Deployment's
port 8080. Both switches are required: ray.enabled renders the RayCluster,
ENABLE_RAY_SERVE makes the app hand itself to serve.run. Anything that must
target "where the API actually listens" (Ingress backend, metrics discovery)
branches on this.
Usage: {{- if eq (include "openrag-stack.rayServeApi" .) "true" }}
*/}}
{{- define "openrag-stack.rayServeApi" -}}
{{- if and .Values.ray.enabled (eq (toString .Values.env.config.ENABLE_RAY_SERVE) "true") -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
Port every Ray node exports its metrics on, head and workers alike, and the
embedded Ray inside the openrag pod when ray.enabled=false. Kept off
networkPolicy.externalPorts' 8080 on purpose: that rule matches by port number
across every pod in the namespace, and these metrics are unauthenticated.
KubeRay's own default is exactly 8080, so both halves of raycluster.yaml must
override it — see the comments there.
*/}}
{{- define "openrag-stack.rayMetricsPort" -}}
8090
{{- end }}

{{/*
Whether Ray's metrics get a PodMonitor. monitoring.bundled turns it on like the
API's ServiceMonitor: the ingestion and worker-side inference series exist on
Ray's endpoint only, so a stack that scrapes the API alone leaves the alerts
built on them unable to fire.
*/}}
{{- define "openrag-stack.rayPodMonitor" -}}
{{- if or .Values.ray.metrics.podMonitor.enabled .Values.monitoring.bundled -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
Whether the openrag pod starts Ray itself. With ray.enabled=false and
RAY_ADDRESS set, the API attaches to an external cluster (ray.init(address=...))
and starts no metrics agent, so nothing would listen on the embedded Ray's
port: a monitor on it is a target that is always down. Only env.config and
env.secrets are visible here; a RAY_ADDRESS supplied through env.existingSecret
or an external secrets provider is not, which is what ray.externalCluster says.
Never with indexing.backend queue, where no pod starts Ray.
*/}}
{{- define "openrag-stack.embeddedRay" -}}
{{- $address := include "openrag-stack.rayAddress" . -}}
{{- if and (not .Values.ray.enabled) (not $address) (not .Values.ray.externalCluster) (ne (include "openrag-stack.queueBackend" .) "true") -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
The RAY_ADDRESS the API will see, as configmap-env.yaml and secrets-env.yaml
render it: both pass values through tpl, so a raw value can be an expression
that renders empty. Empty when the chart sees none.

The pod reads the ConfigMap, then the Secret (envFrom), so a key in both takes
the Secret's value, even an empty one. env.secrets only reaches that Secret
when the chart renders it: no env.existingSecret and the "values" provider.
Otherwise the Secret is opaque here and env.config is all the chart can read.
*/}}
{{- define "openrag-stack.rayAddress" -}}
{{- $secrets := .Values.env.secrets | default dict -}}
{{- $chartSecret := and (not .Values.env.existingSecret) (eq (.Values.env.secretsProvider.type | default "values") "values") -}}
{{- $raw := dig "RAY_ADDRESS" "" (.Values.env.config | default dict) -}}
{{- if and $chartSecret (hasKey $secrets "RAY_ADDRESS") -}}
{{- $raw = get $secrets "RAY_ADDRESS" -}}
{{- end -}}
{{- tpl (printf "%v" $raw) . | trim -}}
{{- end }}

{{/*
The env Secret's values as the chart renders them, as JSON: each env.secrets
value through tpl, except POSTGRES_PASSWORD, read from postgresql.auth.password
when the chart runs Postgres. secrets-env.yaml renders the Secret from it, and
the API pod's checksum/secret hashes it, so the pods roll exactly when the
Secret's content changes. Only meaningful when the chart renders that Secret:
no env.existingSecret and the "values" provider. With the queue, Ray's settings
stay out of it, as they do of the ConfigMap.
*/}}
{{- define "openrag-stack.envSecretValues" -}}
{{- $values := dict -}}
{{- $queue := eq (include "openrag-stack.queueBackend" .) "true" -}}
{{- range $key, $rawValue := (.Values.env.secrets | default dict) -}}
{{- if not (and $queue (or (hasPrefix "RAY_" $key) (eq $key "ENABLE_RAY_SERVE"))) -}}
{{- /* postgresql.auth.password is the actual credential Postgres enforces:
   read it live instead of trusting env.secrets.POSTGRES_PASSWORD's YAML
   anchor, which only resolves within values.yaml itself and goes stale the
   moment postgresql.auth.password is overridden via --set/-f (anchors don't
   survive Helm's values merge). Falls back to the literal for external
   Postgres (postgresql.enabled=false), where this key is set directly. */ -}}
{{- if and (eq $key "POSTGRES_PASSWORD") $.Values.postgresql.enabled -}}
{{- $_ := set $values $key (printf "%v" $.Values.postgresql.auth.password) -}}
{{- else -}}
{{- $_ := set $values $key (tpl (printf "%v" $rawValue) $) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- toJson $values -}}
{{- end }}

{{/*
The access mode of one of the shared volumes: persistence.volumes.<volume>.accessMode,
else persistence.accessMode, which was the one value for all three before each
volume could set its own.

Usage: {{ include "openrag-stack.volumeAccessMode" (dict "root" . "volume" "data") }}
*/}}
{{- define "openrag-stack.volumeAccessMode" -}}
{{- $persistence := .root.Values.persistence -}}
{{- $volume := index ($persistence.volumes | default dict) .volume | default dict -}}
{{- $mode := toString ($volume.accessMode | default $persistence.accessMode) -}}
{{- if not (has $mode (list "ReadWriteOnce" "ReadWriteOncePod" "ReadWriteMany")) -}}
{{- fail (printf "persistence.volumes.%s.accessMode (or persistence.accessMode) is %q; set ReadWriteOnce, ReadWriteOncePod or ReadWriteMany." .volume $mode) -}}
{{- end -}}
{{- $mode -}}
{{- end }}

{{/*
Whether uploaded files are kept in a bucket (uploadStore.type s3): "true" or "false".
*/}}
{{- define "openrag-stack.uploadStoreS3" -}}
{{- $type := toString (dig "type" "fs" (.Values.uploadStore | default dict)) -}}
{{- if not (has $type (list "fs" "s3")) -}}
{{- fail (printf "uploadStore.type is %q; set it to fs or s3." $type) -}}
{{- end -}}
{{- if eq $type "s3" -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
Whether the pods get the bucket's settings and credentials: "true" with
uploadStore.type s3, and with fs once uploadStore.s3.bucket is set, so the
migration script can run in an openrag pod before the switch.
*/}}
{{- define "openrag-stack.uploadStoreS3Configured" -}}
{{- $bucket := trim (toString (dig "s3" "bucket" "" (.Values.uploadStore | default dict))) -}}
{{- if or (eq (include "openrag-stack.uploadStoreS3" .) "true") $bucket -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
Whether a pod mounts the data volume (DATA_DIR): "true" or "false". With
uploadStore.type fs every pod that indexes reads the uploads from it. With s3
the uploads are in the bucket and nothing else reads DATA_DIR, so the Ray pods
and the queue workers leave it out; the openrag pods keep it while uploadStore.s3.mountDataVolume is
true, for the migration script and a rollback to fs.

Usage: {{ include "openrag-stack.mountsDataVolume" (dict "root" . "pod" "openrag") }} (pod: openrag, ray or worker)
*/}}
{{- define "openrag-stack.mountsDataVolume" -}}
{{- $s3 := eq (include "openrag-stack.uploadStoreS3" .root) "true" -}}
{{- $keep := ne (toString (dig "s3" "mountDataVolume" true (.root.Values.uploadStore | default dict))) "false" -}}
{{- if or (not $s3) (and (eq .pod "openrag") $keep) -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
Whether the openrag pods alone mount the data volume, with an access mode one
node can use at a time: "true" or "false". A rolling update must then not start
the new pod first: on another node, it would wait for the volume the old pod
holds, and the rollout would never finish.
*/}}
{{- define "openrag-stack.dataVolumeOnOneNode" -}}
{{- $s3 := eq (include "openrag-stack.uploadStoreS3" .) "true" -}}
{{- $mounted := eq (include "openrag-stack.mountsDataVolume" (dict "root" . "pod" "openrag")) "true" -}}
{{- $mode := include "openrag-stack.volumeAccessMode" (dict "root" . "volume" "data") -}}
{{- if and $s3 $mounted (ne $mode "ReadWriteMany") -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
The S3_* settings the env ConfigMap carries (see uploadStoreS3Configured), as
JSON. A blank value is left out, so the app keeps its default.
*/}}
{{- define "openrag-stack.uploadStoreS3Env" -}}
{{- $s3 := dig "s3" (dict) (.Values.uploadStore | default dict) -}}
{{- $env := dict "S3_BUCKET" (trim (toString ($s3.bucket | default ""))) -}}
{{- range $key, $field := dict "S3_ENDPOINT_URL" "endpointUrl" "S3_REGION" "region" "S3_ADDRESSING_STYLE" "addressingStyle" "S3_PRESIGN_ENDPOINT_URL" "presignEndpointUrl" -}}
{{- with trim (toString (get $s3 $field | default "")) -}}
{{- $_ := set $env $key . -}}
{{- end -}}
{{- end -}}
{{- $_ := set $env "S3_PRESIGN_DOWNLOADS" (ternary "true" "false" (eq (toString ($s3.presignDownloads | default false)) "true")) -}}
{{- toJson $env -}}
{{- end }}

{{/*
The variables that hand the openrag and Ray pods the bucket's access key pair
from uploadStore.s3.existingSecret, as container env entries, whenever the
bucket's settings are rendered (uploadStoreS3Configured). Nothing without that
Secret: the pods then read the pair from the env Secret, or authenticate with
their workload identity.
*/}}
{{- define "openrag-stack.uploadStoreCredentialsEnv" -}}
{{- if eq (include "openrag-stack.uploadStoreS3Configured" .) "true" -}}
{{- $s3 := .Values.uploadStore.s3 | default dict -}}
{{- $secret := trim (toString ($s3.existingSecret | default "")) -}}
{{- if $secret }}
- name: AWS_ACCESS_KEY_ID
  valueFrom:
    secretKeyRef:
      name: {{ $secret | quote }}
      key: {{ $s3.accessKeyIdKey | default "AWS_ACCESS_KEY_ID" | quote }}
- name: AWS_SECRET_ACCESS_KEY
  valueFrom:
    secretKeyRef:
      name: {{ $secret | quote }}
      key: {{ $s3.secretAccessKeyKey | default "AWS_SECRET_ACCESS_KEY" | quote }}
{{- end }}
{{- end -}}
{{- end }}

{{/*
Refuse uploadStore settings the pods would not run with.

- UPLOAD_STORE and the S3_* keys the ConfigMap renders from uploadStore, set in
  env.config, env.secrets (when the chart renders that Secret) or
  openrag.extraEnv: each would replace the chart's value, and extraEnv only on
  the openrag pods, so the API and the Ray workers could use different stores.
- type s3 without a bucket, which the app refuses at startup.
- With type s3, several openrag replicas on a data volume one node, or one
  pod, can mount at a time: the others could never start.
- With uploadStore.s3.existingSecret, the access key pair also set in
  env.secrets or openrag.extraEnv: the container env entries win over the env
  Secret, so that copy would be silently ignored, and a second extraEnv entry
  of the same name is a duplicate.
- With ray.enabled or indexing.backend queue, the access key pair in
  openrag.extraEnv: the Ray pods and the queue workers don't get it, and they
  read the uploads from the bucket.
- AWS_SECRET_ACCESS_KEY in env.config, a ConfigMap anyone who reads the
  namespace's ConfigMaps can read.
*/}}
{{- define "openrag-stack.validateUploadStore" -}}
{{- $s3 := eq (include "openrag-stack.uploadStoreS3" .) "true" -}}
{{- $config := .Values.env.config | default dict -}}
{{- $chartSecret := and (not .Values.env.existingSecret) (eq (.Values.env.secretsProvider.type | default "values") "values") -}}
{{- $secrets := ternary (.Values.env.secrets | default dict) (dict) $chartSecret -}}
{{- $extraEnv := list -}}
{{- range (.Values.openrag.extraEnv | default list) -}}
{{- $extraEnv = append $extraEnv (toString .name) -}}
{{- end -}}
{{- range $key := list "UPLOAD_STORE" "S3_BUCKET" "S3_ENDPOINT_URL" "S3_REGION" "S3_ADDRESSING_STYLE" "S3_PRESIGN_DOWNLOADS" "S3_PRESIGN_ENDPOINT_URL" -}}
{{- range $source, $keys := dict "env.config" (keys $config) "env.secrets" (keys $secrets) "openrag.extraEnv" $extraEnv -}}
{{- if has $key $keys -}}
{{- fail (printf "%s sets %s, which the chart renders from uploadStore so that the API and the Ray workers use the same store. Remove it from %s and set uploadStore instead." $source $key $source) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and $s3 (not (trim (toString (dig "s3" "bucket" "" (.Values.uploadStore | default dict))))) -}}
{{- fail "uploadStore.type is s3 but uploadStore.s3.bucket is empty: name the bucket, which OpenRAG doesn't create." -}}
{{- end -}}
{{- if and (gt (int .Values.openrag.replicas) 1) (eq (include "openrag-stack.dataVolumeOnOneNode" .) "true") -}}
{{- fail (printf "openrag.replicas is %v, but the access mode of the data volume they all mount is %s (persistence.volumes.data.accessMode, or persistence.accessMode): pods on other nodes, or any second pod with ReadWriteOncePod, could never start. Set ReadWriteMany, keep one replica, or set uploadStore.s3.mountDataVolume to false once the files are migrated." .Values.openrag.replicas (include "openrag-stack.volumeAccessMode" (dict "root" . "volume" "data"))) -}}
{{- end -}}
{{- if eq (include "openrag-stack.uploadStoreS3Configured" .) "true" -}}
{{- $values := .Values.uploadStore.s3 | default dict -}}
{{- with trim (toString ($values.addressingStyle | default "")) -}}
{{- if not (has . (list "auto" "path" "virtual")) -}}
{{- fail (printf "uploadStore.s3.addressingStyle is %q; set auto, path or virtual, or leave it blank." .) -}}
{{- end -}}
{{- end -}}
{{- if hasKey $config "AWS_SECRET_ACCESS_KEY" -}}
{{- fail "env.config sets AWS_SECRET_ACCESS_KEY, which would be stored in a ConfigMap. Put the pair in uploadStore.s3.existingSecret or env.secrets." -}}
{{- end -}}
{{- if trim (toString ($values.existingSecret | default "")) -}}
{{- range $key := list "AWS_ACCESS_KEY_ID" "AWS_SECRET_ACCESS_KEY" -}}
{{- range $source, $keys := dict "env.config" (keys $config) "env.secrets" (keys $secrets) "openrag.extraEnv" $extraEnv -}}
{{- if has $key $keys -}}
{{- fail (printf "%s sets %s, but uploadStore.s3.existingSecret already sets it on the pods, and that value wins. Remove it from %s." $source $key $source) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- else if or .Values.ray.enabled (eq (include "openrag-stack.queueBackend" .) "true") -}}
{{- range $key := list "AWS_ACCESS_KEY_ID" "AWS_SECRET_ACCESS_KEY" -}}
{{- if has $key $extraEnv -}}
{{- $readers := ternary "the Ray pods don't get, and their workers read" "the queue workers don't get, and they read" (eq (include "openrag-stack.queueBackend" $) "false") -}}
{{- fail (printf "openrag.extraEnv sets %s, which %s the uploads from the bucket. Put the key pair in uploadStore.s3.existingSecret or env.secrets." $key $readers) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Whether indexing runs on the Postgres queue (indexing.backend queue) instead of
Ray: "true" or "false".
*/}}
{{- define "openrag-stack.queueBackend" -}}
{{- $backend := toString (dig "backend" "ray" (.Values.indexing | default dict)) -}}
{{- if not (has $backend (list "ray" "queue")) -}}
{{- fail (printf "indexing.backend is %q; set it to ray or queue." $backend) -}}
{{- end -}}
{{- if eq $backend "queue" -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
The queue's lanes this chart can deploy a worker for, as JSON: the key under
indexing.workers and the worker's --lane. A GPU lane also names the PDFLOADER
that sends its files there, and the setting that sizes its engine: the worker
runs as many jobs at once as the engine has slots, whatever --concurrency says.
*/}}
{{- define "openrag-stack.queueLanes" -}}
{{- list
  (dict "key" "cpu" "lane" "cpu")
  (dict "key" "gpuMarker" "lane" "gpu-marker" "loader" "MarkerLoader" "slots" "MARKER_MAX_PROCESSES")
  (dict "key" "gpuDocling" "lane" "gpu-docling" "loader" "DoclingLoader" "slots" "DOCLING_MAX_TASKS_PER_WORKER")
  | toJson -}}
{{- end }}

{{/*
The lanes of queueLanes this release runs a worker on, as JSON: cpu, and each
GPU lane with replicas.
*/}}
{{- define "openrag-stack.workerLanes" -}}
{{- $lanes := list -}}
{{- range $lane := include "openrag-stack.queueLanes" . | fromJsonArray -}}
{{- if or (not $lane.slots) (gt (int (dig $lane.key "replicas" 0 $.Values.indexing.workers)) 0) -}}
{{- $lanes = append $lanes $lane -}}
{{- end -}}
{{- end -}}
{{- $lanes | toJson -}}
{{- end }}

{{/*
How many jobs one worker pod of a lane runs at once: the cpu lane's concurrency,
or a GPU lane's engine slots (2 is the app's default). The chart checks the
slots and sets them on the container, so neither a Secret it can't read nor a
blank value can change what was checked.

Usage: {{ include "openrag-stack.workerJobs" (dict "root" . "lane" $lane) }}
*/}}
{{- define "openrag-stack.workerJobs" -}}
{{- $worker := index .root.Values.indexing.workers .lane.key -}}
{{- if .lane.slots -}}
{{- include "openrag-stack.apiSetting" (dict "root" .root "key" .lane.slots "default" "2" "extraEnv" $worker.extraEnv) -}}
{{- else -}}
{{- $worker.concurrency -}}
{{- end -}}
{{- end }}

{{/*
The port a queue worker serves its /metrics on, behind METRICS_TOKEN like the
API's. The container port, the PodMonitor and the NetworkPolicy follow it.
*/}}
{{- define "openrag-stack.workerMetricsPort" -}}9464{{- end }}

{{/*
Whether the queue workers get a PodMonitor. monitoring.bundled turns it on, as
it does Ray's: without Ray, the ingestion series exist on the workers only.
*/}}
{{- define "openrag-stack.workerPodMonitor" -}}
{{- if and (eq (include "openrag-stack.queueBackend" .) "true") (or .Values.indexing.workers.metrics.podMonitor.enabled .Values.monitoring.bundled) -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
A setting as the API reads it, or its default when unset or blank: a literal
openrag.extraEnv entry, else the env Secret's when the chart renders it, else
env.config's.

Usage: {{ include "openrag-stack.apiSetting" (dict "root" . "key" "POSTGRES_POOL_MAX_SIZE" "default" "20" "extraEnv" .Values.openrag.extraEnv) }}
*/}}
{{- define "openrag-stack.apiSetting" -}}
{{- $values := .root.Values -}}
{{- $raw := dig .key "" ($values.env.config | default dict) -}}
{{- if and (not $values.env.existingSecret) (eq ($values.env.secretsProvider.type | default "values") "values") (hasKey ($values.env.secrets | default dict) .key) -}}
{{- $raw = get $values.env.secrets .key -}}
{{- end -}}
{{- $key := .key -}}
{{- range $entry := .extraEnv | default list -}}
{{- if and (eq (toString $entry.name) $key) (hasKey $entry "value") -}}{{- $raw = $entry.value -}}{{- end -}}
{{- end -}}
{{- tpl (printf "%v" $raw) .root | trim | default .default -}}
{{- end }}

{{/*
An extraEnv list without its entries of these names, as YAML; empty when none is
left. For the settings the chart reads, checks, then sets itself.

Usage: {{ include "openrag-stack.envWithout" (dict "env" .Values.openrag.extraEnv "names" (list "POSTGRES_POOL_MAX_SIZE")) }}
*/}}
{{- define "openrag-stack.envWithout" -}}
{{- $names := .names -}}
{{- $kept := list -}}
{{- range $entry := .env | default list -}}
{{- if not (has (toString $entry.name) $names) -}}{{- $kept = append $kept $entry -}}{{- end -}}
{{- end -}}
{{- if $kept -}}{{- toYaml $kept -}}{{- end -}}
{{- end }}

{{/*
How many pods divide an inference budget at full scale (CONCURRENCY_LIMITER_PODS)
with the queue: a Deployment's replicas plus the one more a rollout runs, a new
API pod beside the old ones, or a replaced worker still finishing its jobs. The
API and the workers each divide their own totals, so each gets its own count.
*/}}
{{- define "openrag-stack.queueApiPods" -}}
{{- add (int .Values.openrag.replicas) 1 -}}
{{- end }}

{{- define "openrag-stack.queueWorkerPods" -}}
{{- $pods := 0 -}}
{{- range $lane := include "openrag-stack.workerLanes" . | fromJsonArray -}}
{{- $pods = add $pods (int (index $.Values.indexing.workers $lane.key).replicas) 1 -}}
{{- end -}}
{{- $pods -}}
{{- end }}

{{/*
The shared volumes of the queue's pods that only one node, or one pod, can
mount at a time, as "name (mode)", comma-separated. Empty when every pod can
run on any node. The data volume counts while the workers mount it, or while
the openrag pods do.

Usage: {{ include "openrag-stack.queueOneNodeVolumes" (dict "root" . "pod" "worker") }}
*/}}
{{- define "openrag-stack.queueOneNodeVolumes" -}}
{{- $volumes := list "venv" "modelWeights" -}}
{{- if eq (include "openrag-stack.mountsDataVolume" .) "true" -}}{{- $volumes = append $volumes "data" -}}{{- end -}}
{{- $found := list -}}
{{- range $volume := $volumes -}}
{{- $mode := include "openrag-stack.volumeAccessMode" (dict "root" $.root "volume" $volume) -}}
{{- if ne $mode "ReadWriteMany" -}}{{- $found = append $found (printf "%s (%s)" $volume $mode) -}}{{- end -}}
{{- end -}}
{{- join ", " $found -}}
{{- end }}

{{/*
The affinity of an openrag or worker pod. When they share a volume one node can
mount at a time, they must run on the same node, or one of them would wait for
the volume forever. Every pod of the group carries the same term and matches it
itself: the first one scheduled may go anywhere, and the others, a replacement
during a rollout included, follow it. Empty when there is nothing to render.

Kubernetes looks for one pod that matches all the required podAffinity terms, so
a term of the operator's own beside this one could never be met: refused.

Usage: {{ include "openrag-stack.queueAffinity" (dict "root" . "path" "openrag" "affinity" .Values.openrag.affinity) }}
*/}}
{{- define "openrag-stack.queueAffinity" -}}
{{- $affinity := deepCopy (.affinity | default dict) -}}
{{- if eq (include "openrag-stack.queueBackend" .root) "true" -}}
{{- $oneNode := include "openrag-stack.queueOneNodeVolumes" (dict "root" .root "pod" "worker") -}}
{{- if $oneNode -}}
{{- $podAffinity := $affinity.podAffinity | default dict -}}
{{- if $podAffinity.requiredDuringSchedulingIgnoredDuringExecution -}}
{{- fail (printf "%s.affinity sets a required podAffinity, but the API and the queue workers share volumes one node can mount at a time (%s), so the chart sets its own to keep them on one node. Use a nodeAffinity or a preferred podAffinity, or set persistence.accessMode to ReadWriteMany." .path $oneNode) -}}
{{- end -}}
{{- $names := list "openrag" -}}
{{- range $lane := include "openrag-stack.workerLanes" .root | fromJsonArray -}}
{{- $names = append $names (printf "indexing-worker-%s" $lane.lane) -}}
{{- end -}}
{{- $selector := dict
  "matchLabels" (dict "app.kubernetes.io/instance" (include "openrag-stack.fullname" .root))
  "matchExpressions" (list (dict "key" "app.kubernetes.io/name" "operator" "In" "values" $names)) -}}
{{- $_ := set $podAffinity "requiredDuringSchedulingIgnoredDuringExecution" (list (dict "topologyKey" "kubernetes.io/hostname" "labelSelector" $selector)) -}}
{{- $_ := set $affinity "podAffinity" $podAffinity -}}
{{- end -}}
{{- end -}}
{{- if $affinity -}}{{- toYaml $affinity -}}{{- end -}}
{{- end }}

{{/*
Fills the shared venv volume before a container of the queue backend starts.
The image carries no dependencies: `uv run` installs them on the volume, and
the API and the workers start together. Without a lock, they would write the
same environment at once. The lock is on a volume, so it holds across nodes; a
file system without locks gets a warning, not a pod that never starts. It is on
the model weights volume, which all these pods mount: uv refuses to create an
environment in a directory that already holds a file. The entrypoint runs the
command under its umask, which keeps the files writable by any UID of group 0.
The container's own env and mounts are passed on: uv may need its package index
or CA bundle.

Usage: {{ include "openrag-stack.syncVenvInitContainer" (dict "root" . "workload" .Values.openrag) }}
*/}}
{{- define "openrag-stack.syncVenvInitContainer" -}}
- name: sync-venv
  image: "{{ .root.Values.openrag.image.registry | default .root.Values.global.image.registry }}/{{ .root.Values.openrag.image.repository }}:{{ .root.Values.openrag.image.tag }}"
  imagePullPolicy: {{ .root.Values.openrag.image.pullPolicy }}
  securityContext:
    {{- include "openrag-stack.mergeSecurityContext" (dict "component" (.root.Values.openrag.containerSecurityContext | default dict) "default" .root.Values.security.containerSecurityContext) | nindent 4 }}
  args:
    - sh
    - -c
    - |
      exec 9>>/app/model_weights/.venv-sync.lock
      flock 9 || echo "The model weights volume has no file locks: syncing the venv without one." >&2
      exec uv sync --no-dev --inexact
  resources:
    {{- toYaml .workload.resources | nindent 4 }}
  {{- with .workload.extraEnv }}
  env:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  envFrom:
    - configMapRef:
        name: {{ include "openrag-stack.fullname" .root }}-env
    - secretRef:
        name: {{ include "openrag-stack.secretName" .root }}
  volumeMounts:
    - name: model-weights
      mountPath: /app/model_weights
    - name: venv
      mountPath: /app/.venv
    {{- with .workload.extraVolumeMounts }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
{{- end }}

{{/*
The Postgres connections one API pod may open with the queue. The chart counts
this value and sets it on the container, so neither a Secret it can't read nor a
blank value can change what was counted.
*/}}
{{- define "openrag-stack.queueApiPool" -}}
{{- include "openrag-stack.apiSetting" (dict "root" . "key" "POSTGRES_POOL_MAX_SIZE" "default" "20" "extraEnv" .Values.openrag.extraEnv) -}}
{{- end }}

{{/*
The connections that pool opens at startup, 5 by default in the app. Set on the
container too: above the maximum, the API fails to start.
*/}}
{{- define "openrag-stack.queueApiPoolMin" -}}
{{- include "openrag-stack.apiSetting" (dict "root" . "key" "POSTGRES_POOL_MIN_SIZE" "default" "5" "extraEnv" .Values.openrag.extraEnv) -}}
{{- end }}

{{/*
The openrag container's resources. With the queue the API parses nothing, so
the GPU that openrag.resources asks for by default is left out: the pod would
wait for a free one at every rollout. A value can't tell the default from a
request made on purpose, so it is left out either way, as is every other name
of NVIDIA's device plugin (nvidia.com/gpu.shared, a MIG profile).
*/}}
{{- define "openrag-stack.apiResources" -}}
{{- $resources := deepCopy (.Values.openrag.resources | default dict) -}}
{{- if eq (include "openrag-stack.queueBackend" .) "true" -}}
{{- range $kind := list "requests" "limits" -}}
{{- range $name := keys (get $resources $kind | default dict) -}}
{{- if hasPrefix "nvidia.com/" $name -}}{{- $_ := unset (get $resources $kind) $name -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- toYaml $resources -}}
{{- end }}

{{/*
Refuse a value that is not a whole number: `int` would read "25s" or 2.5 set
with --set as 0, and the pods would get that. YAML numbers reach the templates
as floats. With "min", refuse a smaller one too.

Usage: {{ include "openrag-stack.requireInteger" (dict "name" "a.b" "value" .Values.a.b "min" 1) }}
*/}}
{{- define "openrag-stack.requireInteger" -}}
{{- $whole := regexMatch "^-?(0|[1-9][0-9]*)$" (toString .value) -}}
{{- if kindIs "float64" .value -}}{{- $whole = eq (floor .value) .value -}}{{- end -}}
{{- if not $whole -}}
{{- fail (printf "%s is %q; set a whole number." .name (toString .value)) -}}
{{- end -}}
{{- if and (hasKey . "min") (lt (int .value) (int .min)) -}}
{{- fail (printf "%s is %v; set %v or more." .name .value .min) -}}
{{- end -}}
{{- end }}

{{/*
The env entries every pod of the queue gets. They repeat the ConfigMap's backend
and fences because a container's own env wins over its envFrom: an env Secret
the chart can't read (env.existingSecret, an external provider) could otherwise
send the pods back to Ray. UV_NO_SYNC because the sync-venv init container has
synced the shared venv: a container restarted on the old image during a rollout
would sync it back, outside the lock, under the pods already on the new one.
*/}}
{{- define "openrag-stack.queueEnv" -}}
- name: INDEXING_BACKEND
  value: "queue"
- name: FILE_FENCES
  value: "postgres"
- name: UV_NO_SYNC
  value: "1"
{{- end }}

{{/*
Refuse indexing settings the pods would not run with.

- INDEXING_BACKEND set to something else than indexing.backend, in env.config,
  env.secrets (when the chart renders that Secret) or openrag.extraEnv. The
  chart picks what it deploys from indexing.backend, so the two must agree.

With indexing.backend queue:
- anything of Ray's: a RayCluster, Ray Serve, a RAY_ADDRESS, an external
  cluster, the Ray dashboard's Ingress, the Ray PodMonitor. The API refuses the
  first ones at startup; the others would point at nothing.
- FILE_FENCES other than postgres, and the local Whisper loader, which both the
  API and the workers refuse at startup.
- no INDEXING_SECRETS_KEY, without which a worker does not start. Checked only
  when the chart renders the Secret.
- INDEXING_BACKEND, FILE_FENCES or AUDIOLOADER set to a blank value, which the
  app skips for its own default, Ray's.
- the settings the chart computes per pod, or renders for all of them, set in
  an extraEnv list or, for CONCURRENCY_LIMITER_PODS, in the shared env.
- what names the jobs' database, set in an extraEnv list: the workers would poll
  another one than the API queues in. VDB_COLLECTION_NAME is part of it: the
  database is named after it when POSTGRES_DATABASE is unset.
- the API's POSTGRES_POOL_MAX_SIZE or POSTGRES_POOL_MIN_SIZE from a valueFrom,
  which can't be checked, and a minimum above the maximum: the API would not start.
- a count or a duration that is not a whole number, which would render as 0, or
  one too low: a negative pool or reserve would loosen the connection check.
- a CPU lane without a pod, or PDFLOADER naming the parser of a GPU lane
  without one: the files would wait forever, with no error.
- a worker concurrency below 1 (a GPU lane's is its engine's slots), and a
  Postgres pool too small for it: each vector write holds a connection (#1667),
  and claims and reports need another. This is the chart's rule: the worker
  accepts a pool of 2, and makes the other writes wait. #1724 stops holding the
  connection: drop the check with it.
- several workers on a volume one node can mount at a time, and any worker on
  one that a single pod can.
- different nodeSelectors for the API and the worker on such a volume: the first
  pod could start on a node the other may not use.
- more Postgres connections at full scale, during one rollout, than the server
  accepts.
*/}}
{{- define "openrag-stack.validateIndexing" -}}
{{- $backend := ternary "queue" "ray" (eq (include "openrag-stack.queueBackend" .) "true") -}}
{{- $set := toString (include "openrag-stack.apiSetting" (dict "root" . "key" "INDEXING_BACKEND" "default" $backend "extraEnv" .Values.openrag.extraEnv)) -}}
{{- if ne $set $backend -}}
{{- fail (printf "INDEXING_BACKEND is %q in env.config, env.secrets or openrag.extraEnv, but indexing.backend is %q, which decides what the chart deploys. Remove INDEXING_BACKEND and set indexing.backend." $set $backend) -}}
{{- end -}}
{{- if eq $backend "queue" -}}
{{- $config := .Values.env.config | default dict -}}
{{- $chartSecret := and (not .Values.env.existingSecret) (eq (.Values.env.secretsProvider.type | default "values") "values") -}}
{{- $secrets := ternary (.Values.env.secrets | default dict) (dict) $chartSecret -}}
{{- range $setting, $on := dict
  "ray.enabled" .Values.ray.enabled
  "ray.externalCluster" .Values.ray.externalCluster
  "ray.metrics.podMonitor.enabled" .Values.ray.metrics.podMonitor.enabled
  "openrag.rayDashboard.ingress.enabled" .Values.openrag.rayDashboard.ingress.enabled
  "ENABLE_RAY_SERVE" (has (include "openrag-stack.apiSetting" (dict "root" . "key" "ENABLE_RAY_SERVE" "default" "") | lower) (list "true" "1" "yes" "on"))
  "RAY_ADDRESS" (include "openrag-stack.rayAddress" .) -}}
{{- if $on -}}
{{- fail (printf "%s is set with indexing.backend queue, which runs without Ray. Unset it, or set indexing.backend to ray." $setting) -}}
{{- end -}}
{{- end -}}
{{- range $source, $values := dict "env.config" $config "env.secrets" $secrets -}}
{{- range $key := list "INDEXING_BACKEND" "FILE_FENCES" "AUDIOLOADER" -}}
{{- if and (hasKey $values $key) (not (trim (tpl (toString (get $values $key)) $))) -}}
{{- fail (printf "%s.%s is blank with indexing.backend queue: the app skips a blank value for its own default, which is Ray's. Remove it; the chart sets the queue's." $source $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $fences := include "openrag-stack.apiSetting" (dict "root" . "key" "FILE_FENCES" "default" "postgres") -}}
{{- if ne $fences "postgres" -}}
{{- fail (printf "FILE_FENCES is %q with indexing.backend queue: a queue job holds its file's fence in Postgres. Remove it from env.config or env.secrets; the chart sets postgres." $fences) -}}
{{- end -}}
{{- if eq (include "openrag-stack.apiSetting" (dict "root" . "key" "AUDIOLOADER" "default" "OpenAIAudioLoader")) "LocalWhisperLoader" -}}
{{- fail "AUDIOLOADER is LocalWhisperLoader with indexing.backend queue: it transcribes on Ray. Remove it from env.config or env.secrets; the chart sets OpenAIAudioLoader, which uses the speech-to-text endpoint." -}}
{{- end -}}
{{- if and $chartSecret (not (trim (tpl (toString (dig "INDEXING_SECRETS_KEY" "" $secrets)) .))) -}}
{{- fail "env.secrets.INDEXING_SECRETS_KEY must be set with indexing.backend queue: it encrypts the callback tokens stored with the jobs, and a worker does not start without it. Generate one with: openssl rand -base64 32 | tr '+/' '-_'" -}}
{{- end -}}
{{- range $source, $keys := dict "env.config" (keys $config) "env.secrets" (keys $secrets) -}}
{{- if has "CONCURRENCY_LIMITER_PODS" $keys -}}
{{- fail (printf "%s sets CONCURRENCY_LIMITER_PODS, which the chart computes for the API and for the workers from their replicas. Remove it." $source) -}}
{{- end -}}
{{- end -}}
{{- range $entry := .Values.openrag.extraEnv | default list -}}
{{- if has (toString $entry.name) (list "INDEXING_BACKEND" "INDEXING_SECRETS_KEY" "FILE_FENCES" "AUDIOLOADER" "PDFLOADER" "CONCURRENCY_LIMITER_PODS" "UV_NO_SYNC" "POSTGRES_HOST" "POSTGRES_PORT" "POSTGRES_DATABASE" "VDB_COLLECTION_NAME") -}}
{{- fail (printf "openrag.extraEnv sets %s, which the API and the queue workers must agree on, or the chart computes. Remove it; what they share goes in env.config or the env Secret." $entry.name) -}}
{{- end -}}
{{- if and (has (toString $entry.name) (list "POSTGRES_POOL_MAX_SIZE" "POSTGRES_POOL_MIN_SIZE")) (or $entry.valueFrom (not (hasKey $entry "value"))) -}}
{{- fail (printf "openrag.extraEnv sets %s from a valueFrom, which the chart can't read, so it can't check the API's Postgres pool. Give it a literal value." $entry.name) -}}
{{- end -}}
{{- end -}}
{{- $apiPool := include "openrag-stack.queueApiPool" . -}}
{{- $apiPoolMin := include "openrag-stack.queueApiPoolMin" . -}}
{{- range $check := list
  (dict "name" "POSTGRES_POOL_MAX_SIZE" "value" $apiPool "min" 1)
  (dict "name" "POSTGRES_POOL_MIN_SIZE" "value" $apiPoolMin "min" 0)
  (dict "name" "openrag.replicas" "value" .Values.openrag.replicas "min" 0)
  (dict "name" "indexing.workers.shutdownGraceSeconds" "value" .Values.indexing.workers.shutdownGraceSeconds "min" 0)
  (dict "name" "indexing.postgres.maxConnections" "value" .Values.indexing.postgres.maxConnections "min" 1)
  (dict "name" "indexing.postgres.reservedConnections" "value" .Values.indexing.postgres.reservedConnections "min" 0) -}}
{{- include "openrag-stack.requireInteger" $check -}}
{{- end -}}
{{- if gt (int $apiPoolMin) (int $apiPool) -}}
{{- fail (printf "POSTGRES_POOL_MIN_SIZE is %s for the API (5 when unset), above its POSTGRES_POOL_MAX_SIZE of %s: the API would not start. Lower POSTGRES_POOL_MIN_SIZE too, or raise the maximum." $apiPoolMin $apiPool) -}}
{{- end -}}
{{- /* Twice the replicas, not queueApiPods: a stopping pod keeps its pool until
   it exits, and Kubernetes doesn't count it in maxSurge. A rollout can so run
   every old pod beside every new one. The lanes below count the same: a worker
   may take terminationGracePeriodSeconds to stop, and the next one is stopped
   minReadySeconds after a new pod starts. One rollout: another started before
   the old pods exit adds theirs, and no fixed count covers that. */ -}}
{{- $connections := mul 2 (int .Values.openrag.replicas) (int $apiPool) -}}
{{- $detail := printf "%d for the API" $connections -}}
{{- $workers := 0 -}}
{{- $reserved := list "INDEXING_BACKEND" "INDEXING_SECRETS_KEY" "FILE_FENCES" "AUDIOLOADER" "PDFLOADER" "CONCURRENCY_LIMITER_PODS" "UV_NO_SYNC" "POSTGRES_HOST" "POSTGRES_PORT" "POSTGRES_DATABASE" "VDB_COLLECTION_NAME" "POSTGRES_POOL_MIN_SIZE" "POSTGRES_POOL_MAX_SIZE" "RAY_ADDRESS" "ENABLE_RAY_SERVE" "UPLOAD_STORE" "S3_BUCKET" "S3_ENDPOINT_URL" "S3_REGION" "S3_ADDRESSING_STYLE" "S3_PRESIGN_DOWNLOADS" "S3_PRESIGN_ENDPOINT_URL" "AWS_ACCESS_KEY_ID" "AWS_SECRET_ACCESS_KEY" -}}
{{- $pdfLoader := include "openrag-stack.apiSetting" (dict "root" . "key" "PDFLOADER" "default" "PyMuPDFLoader") -}}
{{- range $lane := include "openrag-stack.queueLanes" . | fromJsonArray -}}
{{- $replicas := dig $lane.key "replicas" 0 $.Values.indexing.workers -}}
{{- include "openrag-stack.requireInteger" (dict "name" (printf "indexing.workers.%s.replicas" $lane.key) "value" $replicas) -}}
{{- if and $lane.slots (lt (int $replicas) 0) -}}
{{- fail (printf "indexing.workers.%s.replicas is %v; set 0 for no worker on the lane, or more." $lane.key $replicas) -}}
{{- end -}}
{{- if and $lane.slots (eq $pdfLoader $lane.loader) (lt (int $replicas) 1) -}}
{{- fail (printf "PDFLOADER is %s, which sends the PDFs and the emails to the %s lane, but indexing.workers.%s.replicas is %v: with no worker on the lane, they would wait forever. Set at least 1, or another PDFLOADER." $pdfLoader $lane.lane $lane.key $replicas) -}}
{{- end -}}
{{- end -}}
{{- range $lane := include "openrag-stack.workerLanes" . | fromJsonArray -}}
{{- $path := printf "indexing.workers.%s" $lane.key -}}
{{- $worker := index $.Values.indexing.workers $lane.key -}}
{{- include "openrag-stack.requireInteger" (dict "name" (printf "%s.postgresPoolMaxSize" $path) "value" $worker.postgresPoolMaxSize) -}}
{{- if lt (int $worker.replicas) 1 -}}
{{- fail (printf "%s.replicas is %v: with no worker on the lane, its files would wait forever. Set at least 1." $path $worker.replicas) -}}
{{- end -}}
{{- if $lane.slots -}}
{{- if hasKey $worker "concurrency" -}}
{{- fail (printf "%s.concurrency is set, but the lane runs as many jobs as its engine has slots. Remove it, and set %s in env.config or %s.extraEnv." $path $lane.slots $path) -}}
{{- end -}}
{{- range $entry := $worker.extraEnv | default list -}}
{{- if and (eq (toString $entry.name) $lane.slots) (or $entry.valueFrom (not (hasKey $entry "value"))) -}}
{{- fail (printf "%s.extraEnv sets %s from a valueFrom, which the chart can't read, so it can't check that the pod's Postgres pool fits its jobs. Give it a literal value." $path $lane.slots) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $jobs := include "openrag-stack.workerJobs" (dict "root" $ "lane" $lane) -}}
{{- $jobsSetting := $lane.slots | default (printf "%s.concurrency" $path) -}}
{{- include "openrag-stack.requireInteger" (dict "name" $jobsSetting "value" $jobs) -}}
{{- if lt (int $jobs) 1 -}}
{{- fail (printf "%s is %s; set at least 1." $jobsSetting $jobs) -}}
{{- end -}}
{{- if le (int $worker.postgresPoolMaxSize) (int $jobs) -}}
{{- fail (printf "%s.postgresPoolMaxSize is %v for %s jobs at once: the chart wants a connection for each job's vector write, which holds one until Milvus answers (#1667), and another for claims and reports. Set more than %s." $path $worker.postgresPoolMaxSize $jobs $jobsSetting) -}}
{{- end -}}
{{- range $entry := $worker.extraEnv | default list -}}
{{- if has (toString $entry.name) $reserved -}}
{{- fail (printf "%s.extraEnv sets %s, which the chart sets, or which the API and the workers must share. Remove it; what they share goes in env.config or the env Secret." $path $entry.name) -}}
{{- end -}}
{{- end -}}
{{- $workers = add $workers (int $worker.replicas) -}}
{{- $laneConnections := mul 2 (int $worker.replicas) (add (int $worker.postgresPoolMaxSize) 1) -}}
{{- $connections = add $connections $laneConnections -}}
{{- $detail = printf "%s, %d for the %s lane" $detail $laneConnections $lane.lane -}}
{{- end -}}
{{- $oneNode := include "openrag-stack.queueOneNodeVolumes" (dict "root" . "pod" "worker") -}}
{{- if contains "ReadWriteOncePod" $oneNode -}}
{{- fail (printf "indexing.backend queue runs the API and the workers in their own pods, but they share volumes a single pod can mount: %s. Set persistence.accessMode (or the volume's own accessMode) to ReadWriteMany; uploadStore.type s3 takes the workers off the data volume." $oneNode) -}}
{{- end -}}
{{- if and $oneNode (gt $workers 1) -}}
{{- fail (printf "indexing.workers runs %d worker pods, but they share volumes one node can mount at a time: %s. Workers on other nodes could never start. Set persistence.accessMode (or the volume's own accessMode) to ReadWriteMany, or keep one worker; uploadStore.type s3 takes the workers off the data volume." $workers $oneNode) -}}
{{- end -}}
{{- if $oneNode -}}
{{- range $lane := include "openrag-stack.workerLanes" . | fromJsonArray -}}
{{- $selector := (index $.Values.indexing.workers $lane.key).nodeSelector | default dict -}}
{{- if ne (toJson $selector) (toJson ($.Values.openrag.nodeSelector | default dict)) -}}
{{- fail (printf "openrag.nodeSelector and indexing.workers.%s.nodeSelector differ, but the API and the worker share volumes one node can mount at a time: %s. The first to start could pick a node the other may not use. Give both the same nodeSelector, or set persistence.accessMode (or the volume's own accessMode) to ReadWriteMany." $lane.key $oneNode) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $reservedConnections := int .Values.indexing.postgres.reservedConnections -}}
{{- $needed := add $connections $reservedConnections -}}
{{- if gt $needed (int .Values.indexing.postgres.maxConnections) -}}
{{- fail (printf "At full scale, during one rollout, the pods can open %d Postgres connections (%s), and %d are kept for others: %d in all, but indexing.postgres.maxConnections is %v. Run fewer replicas, lower POSTGRES_POOL_MAX_SIZE (API) or postgresPoolMaxSize (workers), or raise max_connections on the server, then this value." $connections $detail $reservedConnections $needed .Values.indexing.postgres.maxConnections) -}}
{{- end -}}
{{- end -}}
{{- end }}
