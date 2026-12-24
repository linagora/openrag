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
ENABLE_RAY_SERVE makes the app hand itself to serve.run. The RAY_ADDRESS that
templates/openrag.yaml requires with ray.enabled is what puts Serve on that
cluster rather than in a Ray started inside the openrag pod. Anything that must
target "where the API actually listens" (Ingress backend, metrics discovery)
branches on this.
Usage: {{- if eq (include "openrag-stack.rayServeApi" .) "true" }}
*/}}
{{- define "openrag-stack.rayServeApi" -}}
{{- if and .Values.ray.enabled (eq (include "openrag-stack.rayServeEnabled" .) "true") -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
"true" when the container starts Ray Serve: ENABLE_RAY_SERVE as the pod sees it
(see openrag-stack.envValue) is exactly "true", the only value on which
infra/scripts/entrypoint.sh runs Serve instead of uvicorn. The app's config
loader reads the same variable more loosely (true, 1 or yes in any case), so a
value the two read differently fails the render: True or 1 would start uvicorn
with the app configured for Serve. So does a value the loader rejects at
startup. Blank is unset, off for both.
*/}}
{{- define "openrag-stack.rayServeEnabled" -}}
{{- $value := include "openrag-stack.envValue" (dict "root" . "key" "ENABLE_RAY_SERVE") -}}
{{- if and $value (ne $value "true") (not (has (lower $value) (list "false" "0" "no"))) -}}
{{- fail (printf "ENABLE_RAY_SERVE is %q: set it to true or false. The container starts Ray Serve only on exactly \"true\", and the app reads other spellings differently or refuses them." $value) -}}
{{- end -}}
{{- if eq $value "true" -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
Refuses an env.config or env.secrets key set to null. Helm removes a null from
the merged values only for a key the chart's own values.yaml defines; for any
other key (RAY_ADDRESS, which values-linagora.yaml sets, is one) the null stays,
and the ConfigMap or the Secret would carry the string "<nil>". Errors name
the key, never a value.
*/}}
{{- define "openrag-stack.refuseNullEnvValues" -}}
{{- $sections := list "config" -}}
{{- if and (not .Values.env.existingSecret) (eq (.Values.env.secretsProvider.type | default "values") "values") -}}
{{- $sections = append $sections "secrets" -}}
{{- end -}}
{{- range $section := $sections -}}
{{- range $key, $value := (index $.Values.env $section | default dict) -}}
{{- if kindIs "invalid" $value -}}
{{- fail (printf "env.%s.%s is null, which would reach the pods as the string \"<nil>\": set it to \"\" to leave it empty." $section $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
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
*/}}
{{- define "openrag-stack.embeddedRay" -}}
{{- $address := include "openrag-stack.rayAddress" . -}}
{{- if and (not .Values.ray.enabled) (not $address) (not .Values.ray.externalCluster) -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
The RAY_ADDRESS the API will see (see openrag-stack.envValue), trimmed. Empty
when the chart sees none, or "" (the API then starts the embedded Ray, as Ray
itself does on an empty RAY_ADDRESS).
*/}}
{{- define "openrag-stack.rayAddress" -}}
{{- include "openrag-stack.envValue" (dict "root" . "key" "RAY_ADDRESS") | trim -}}
{{- end }}

{{/*
An env var's value as configmap-env.yaml and secrets-env.yaml render it: both
pass values through tpl, so a raw value can be an expression that renders
empty. Empty when the chart sees none.

The pod reads the ConfigMap, then the Secret (envFrom), so a key in both takes
the Secret's value, even an empty one. env.secrets only reaches that Secret
when the chart renders it: no env.existingSecret and the "values" provider.
Otherwise the Secret is opaque here and env.config is all the chart can read.
Usage: {{ include "openrag-stack.envValue" (dict "root" . "key" "RAY_ADDRESS") }}
*/}}
{{- define "openrag-stack.envValue" -}}
{{- $root := .root -}}
{{- include "openrag-stack.refuseNullEnvValues" $root -}}
{{- $secrets := $root.Values.env.secrets | default dict -}}
{{- $chartSecret := and (not $root.Values.env.existingSecret) (eq ($root.Values.env.secretsProvider.type | default "values") "values") -}}
{{- $raw := dig .key "" ($root.Values.env.config | default dict) -}}
{{- if and $chartSecret (hasKey $secrets .key) -}}
{{- $raw = get $secrets .key -}}
{{- end -}}
{{- tpl (printf "%v" $raw) $root -}}
{{- end }}

{{/*
The env Secret's values as the chart renders them, as JSON: each env.secrets
value through tpl, except POSTGRES_PASSWORD, read from postgresql.auth.password
when the chart runs Postgres. secrets-env.yaml renders the Secret from it, and
the API pod's checksum/secret hashes it, so the pods roll exactly when the
Secret's content changes. Only meaningful when the chart renders that Secret:
no env.existingSecret and the "values" provider.
*/}}
{{- define "openrag-stack.envSecretValues" -}}
{{- $values := dict -}}
{{- range $key, $rawValue := (.Values.env.secrets | default dict) -}}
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
leave it out; the openrag pods keep it while uploadStore.s3.mountDataVolume is
true, for the migration script and a rollback to fs.

Usage: {{ include "openrag-stack.mountsDataVolume" (dict "root" . "pod" "openrag") }} (pod: openrag or ray)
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
- With ray.enabled, the access key pair in openrag.extraEnv: the Ray pods don't
  get it, and their workers read the uploads from the bucket.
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
{{- else if .Values.ray.enabled -}}
{{- range $key := list "AWS_ACCESS_KEY_ID" "AWS_SECRET_ACCESS_KEY" -}}
{{- if has $key $extraEnv -}}
{{- fail (printf "openrag.extraEnv sets %s, which the Ray pods don't get, and their workers read the uploads from the bucket. Put the key pair in uploadStore.s3.existingSecret or env.secrets." $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}
