{{- define "sortyard.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 50 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 50 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "sortyard.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "sortyard.selector" -}}
app.kubernetes.io/name: {{ .root.Chart.Name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- /* The one Sortyard image, as every Sortyard container names it. With image.digest set it is
named by that digest and by nothing else (repository@sha256:...): the tag of a published image
is its commit, which this chart does not know, and a tag beside a digest is not looked at by
the container runtime, so rendering one would only show a name that may not exist. */ -}}
{{- define "sortyard.image" -}}
{{- $digest := .Values.image.digest -}}
{{- if or (kindIs "invalid" $digest) (and (kindIs "string" $digest) (eq $digest "")) -}}
{{- printf "%s:%s" .Values.image.repository (.Values.image.tag | default .Chart.AppVersion) -}}
{{- else -}}
{{- /* Anything else must be a digest: 0 or false is not "no digest", it is a mistake. */ -}}
{{- if not (and (kindIs "string" $digest) (regexMatch "^sha256:[0-9a-f]{64}$" $digest)) -}}
{{- fail (printf "image.digest must be sha256: followed by 64 lower-case hex characters, not %q" (toString $digest)) -}}
{{- end -}}
{{- printf "%s@%s" .Values.image.repository $digest -}}
{{- end -}}
{{- end -}}

{{- define "sortyard.postgres.fullname" -}}
{{- printf "%s-postgres" (include "sortyard.fullname" .) -}}
{{- end -}}

{{- define "sortyard.postgres.host" -}}
{{- if .Values.postgres.enabled -}}
{{- include "sortyard.postgres.fullname" . -}}
{{- else -}}
{{- required "postgres.external.host is required when postgres.enabled=false" .Values.postgres.external.host -}}
{{- end -}}
{{- end -}}

{{- define "sortyard.postgres.port" -}}
{{- if .Values.postgres.enabled -}}5432{{- else -}}{{ .Values.postgres.external.port }}{{- end -}}
{{- end -}}

{{- define "sortyard.postgres.secretName" -}}
{{- .Values.postgres.auth.existingSecret | default (include "sortyard.postgres.fullname" .) -}}
{{- end -}}

{{- /*
The workflow engine server (templates/engine.yaml). Its store is a Postgres server and nothing
else: engine.database.host when set (an external server, with its own required Secret
reference), otherwise the same server as the API's.
*/ -}}
{{- define "sortyard.engine.fullname" -}}
{{- printf "%s-engine" (include "sortyard.fullname" .) -}}
{{- end -}}

{{- define "sortyard.engine.target" -}}
{{- printf "%s:%v" (include "sortyard.engine.fullname" .) .Values.engine.service.port -}}
{{- end -}}

{{- /* An engine image reference: a version tag (never a moving one such as latest or main),
and its digest. A digest this chart knows belongs to one version; under another tag it is a
stale pin, and the render fails. */ -}}
{{- define "sortyard.engine.image" -}}
{{- $tag := toString (required "an engine image needs a tag (a pinned version)" .tag) -}}
{{- if not (regexMatch "^[0-9]+\\.[0-9]+\\.[0-9]+([.-][A-Za-z0-9.-]+)?$" $tag) -}}
{{- fail (printf "an engine image must be pinned to a version such as 1.32.2, not %q" $tag) -}}
{{- end -}}
{{- $known := dict "sha256:7bf69188a6232fea14869b9cef3d94aa82a1601d99517f7e86c71f22da4e0670" "1.32.2" "sha256:4a95866efba29d7e17ab012df5232795e8b0ad0f7d5f9d1ec4df321f7792a754" "1.32.2" -}}
{{- with .digest -}}
{{- $of := get $known . -}}
{{- if and $of (ne $of $tag) -}}
{{- fail (printf "engine image %s: tag %s is pinned to the digest of %s; change the digest with the tag, or clear it" $.repository $tag $of) -}}
{{- end -}}
{{- end -}}
{{- printf "%s:%s" .repository $tag -}}
{{- with .digest }}@{{ . }}{{ end -}}
{{- end -}}

{{- define "sortyard.engine.database.host" -}}
{{- .Values.engine.database.host | default (include "sortyard.postgres.host" .) -}}
{{- end -}}

{{- define "sortyard.engine.database.port" -}}
{{- if .Values.engine.database.host -}}{{ .Values.engine.database.port }}{{- else -}}{{ include "sortyard.postgres.port" . }}{{- end -}}
{{- end -}}

{{- define "sortyard.engine.database.username" -}}
{{- if .Values.engine.database.host -}}
{{- required "engine.database.username is required when engine.database.host is set" .Values.engine.database.username -}}
{{- else -}}
{{- .Values.postgres.auth.username -}}
{{- end -}}
{{- end -}}

{{- /* The Secret (key `password`) the engine reads its database password from. Only the
chart's own Postgres has a default; an external database must name its Secret. */ -}}
{{- define "sortyard.engine.database.secretName" -}}
{{- if .Values.engine.database.host -}}
{{- required "engine.database.existingSecret is required when engine.database.host is set: the name of a Secret with key `password` for the engine's external database" .Values.engine.database.existingSecret -}}
{{- else if .Values.postgres.enabled -}}
{{- include "sortyard.postgres.secretName" . -}}
{{- else -}}
{{- required "postgres.auth.existingSecret is required when engine.enabled=true and postgres.enabled=false: the name of a Secret with key `password` for the external database (or set engine.database.host and engine.database.existingSecret to give the engine its own)" .Values.postgres.auth.existingSecret -}}
{{- end -}}
{{- end -}}

{{- /*
The kernel service (templates/kernel.yaml). Its files are two ConfigMaps: the lane capability
files (mounted by the API too), and the kernel's own (worker configuration, decision policy,
the init container's script).
*/ -}}
{{- define "sortyard.kernel.fullname" -}}
{{- printf "%s-kernel" (include "sortyard.fullname" .) -}}
{{- end -}}

{{- define "sortyard.lanes.fullname" -}}
{{- printf "%s-lanes" (include "sortyard.fullname" .) -}}
{{- end -}}

{{- /* The lane capability files, one key per lane: <name>.toml. */ -}}
{{- define "sortyard.lanes.data" -}}
{{- if not .Values.kernel.lanes -}}
{{- fail "kernel.lanes is required when kernel.enabled=true: at least one lane capability file (name: text)" -}}
{{- end -}}
{{- range $name, $text := .Values.kernel.lanes }}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]*[a-z0-9])?$" $name) }}
{{- fail (printf "kernel.lanes: %q is not a file name of lower-case letters, digits and dashes" $name) }}
{{- end }}
{{- if not $text }}
{{- fail (printf "kernel.lanes.%s is empty: it is the text of a lane capability file" $name) }}
{{- end }}
{{ printf "%s.toml" $name }}: {{ toJson $text }}
{{- end }}
{{- end -}}

{{- /* Every Secret this release itself reads, by name, as a JSON array: the GitHub Apps' keys, the
databases' passwords, the worker cluster's access and the other services' credentials. The kernel
gives no key of one to a command item, whatever a lane calls it (sy-command-runs, R1). A Secret
reference added to the chart is added here (tests/test_chart.py holds the two together). */ -}}
{{- define "sortyard.ownSecrets" -}}
{{- $k := .Values.kernel -}}
{{- $names := list $k.github.appKeySecret (include "sortyard.kernel.database.secretName" .) (include "sortyard.engine.database.secretName" .) $k.workers.clusterSecret -}}
{{- range $k.github.apps }}{{ $names = append $names .appKeySecret }}{{ end -}}
{{- $names = append $names (dig "secret" "name" "" ($k.worker.lessons | default dict)) -}}
{{- $names = append $names (dig "auth" "oidc" "existingSecret" "" $k) -}}
{{- $notify := .Values.notify | default dict -}}
{{- $names = append $names (dig "tokenSecret" "name" "" $notify) -}}
{{- range $notify.secrets }}{{ $names = append $names . }}{{ end -}}
{{- range .Values.imagePullSecrets }}{{ $names = append $names .name }}{{ end -}}
{{- $said := list -}}
{{- range compact $names }}{{ $said = append $said (toString .) }}{{ end -}}
{{- $said | uniq | sortAlpha | toJson -}}
{{- end -}}

{{- /* The worker configuration file (sortyard.services.kernel reads it), as TOML: a JSON string
or array of strings is the same TOML value. */ -}}
{{- define "sortyard.kernel.workerConfig" -}}
{{- $w := .Values.kernel.worker -}}
{{- with $w.gitUrl }}
git-url = {{ toJson . }}
{{- end }}
{{- with $w.command }}
command = {{ toJson . }}
{{- end }}
{{- with $w.deadlineSeconds }}
deadline = {{ int . }}
{{- end }}
{{- with $w.ttlSeconds }}
ttl = {{ int . }}
{{- end }}
{{- with $w.tokenAgeSeconds }}
token-age = {{ int . }}
{{- end }}
{{- with $w.doctrine }}
{{- /* toJson leaves DEL (U+007F) as it is: escaped, so the rendered ConfigMap parses */}}
doctrine = {{ toJson . | replace (printf "%c" 127) "\\u007f" }}
{{- end }}
own-secrets = {{ include "sortyard.ownSecrets" . | trim }}

[agents]
{{- range $mode := list "build" "fix" "review" }}
{{- $argv := index $w.agents $mode }}
{{- if and (not $argv) (not $w.providers) }}
{{- fail (printf "kernel.worker.agents.%s is required when kernel.enabled=true and kernel.worker.providers is empty: the agent command (an argv) for %s work" $mode $mode) }}
{{- end }}
{{- if $argv }}
{{ $mode }} = {{ toJson $argv | replace (printf "%c" 127) "\\u007f" }}
{{- end }}
{{- end }}
{{- /* The spec stage's command (SY-DEC-045): optional; a project with no spec stage needs none */}}
{{- with index $w.agents "spec" }}
spec = {{ toJson . | replace (printf "%c" 127) "\\u007f" }}
{{- end }}
{{- /* The design workflow's two commands (SY-DEC-046) and the non-code workflow's two
(sy-noncode-delivery-jobs): optional likewise */}}
{{- range $mode := list "design" "design-review" "draft" "delivery-review" }}
{{- with index $w.agents $mode }}
{{ $mode }} = {{ toJson . | replace (printf "%c" 127) "\\u007f" }}
{{- end }}
{{- end }}

{{- range $name, $p := $w.providers }}

[providers.{{ $name }}]
{{- if or (not (kindIs "slice" $p.argv)) (not $p.argv) (not (kindIs "slice" (default (list) $p.secrets))) }}
{{- fail (printf "kernel.worker.providers.%s.argv (not empty) and .secrets must be lists" $name) }}
{{- end }}
argv = {{ toJson $p.argv }}
secrets = {{ toJson (default (list) $p.secrets) }}
{{- with $p.effortFlag }}
effort-flag = {{ toJson . }}
{{- end }}
{{- with $p.credentials }}
{{- if not (kindIs "slice" .) }}
{{- fail (printf "kernel.worker.providers.%s.credentials must be a list of credential kinds" $name) }}
{{- end }}
credentials = {{ toJson . }}
{{- end }}
{{- with $p.envFrom }}
{{- if not (kindIs "slice" .) }}
{{- fail (printf "kernel.worker.providers.%s.envFrom must be a list of Secret names" $name) }}
{{- end }}
env-from = {{ toJson . }}
{{- end }}
{{- with $p.credentialPaths }}
credential-paths = { {{- $first := true }}{{ range $kind, $path := . }}{{ if not $first }},{{ end }} {{ toJson $kind }} = {{ toJson $path }}{{ $first = false }}{{ end }} }
{{- end }}
{{- end }}

[secrets]
{{- range $name, $ref := $w.secrets }}
{{ toJson $name }} = { secret = {{ toJson (required (printf "kernel.worker.secrets.%s.secret is required" $name) $ref.secret) }}, key = {{ toJson (required (printf "kernel.worker.secrets.%s.key is required" $name) $ref.key) }} }
{{- end }}

[services]
{{- range $name, $url := $w.services }}
{{ toJson $name }} = {{ toJson $url }}
{{- end }}
{{- with .Values.kernel.workers.keep | default dict }}
{{- if .storageClass }}
{{- $size := toString (required "kernel.workers.keep.size is required with kernel.workers.keep.storageClass" .size) }}
{{- /* A Kubernetes quantity, and not zero, as sortyard.lane.worker.Keep holds it. */ -}}
{{- if not (and (regexMatch "^[+]?([0-9]+([.][0-9]*)?|[.][0-9]+)([KMGTPE]i|[numkMGTPE]|[eE][+-]?[0-9]{1,9})?$" $size) (regexMatch "^[+]?[0-9.]*[1-9]" $size)) }}
{{- fail (printf "kernel.workers.keep.size: %q is not a quantity of storage (10Gi, say)" $size) }}
{{- end }}

[keep]
storage-class = {{ toJson (toString .storageClass) }}
size = {{ toJson $size }}
{{- end }}
{{- end }}
{{- with $w.lessons }}

[lessons]
url = {{ toJson (required "kernel.worker.lessons.url is required" .url) }}
team = {{ toJson (required "kernel.worker.lessons.team is required" .team) }}
secret = { secret = {{ toJson (required "kernel.worker.lessons.secret.name is required" (.secret).name) }}, key = {{ toJson (required "kernel.worker.lessons.secret.key is required" (.secret).key) }} }

[lessons.projects]
{{- range $lane, $project := .projects }}
{{ toJson $lane }} = {{ toJson $project }}
{{- end }}

[lessons.budgets]
{{- range $mode, $budget := .budgets }}
{{ toJson $mode }} = {{ toJson $budget }}
{{- end }}
{{- end }}
{{- end -}}

{{- /* The Secret (key `password`) the kernel reads the database password from: the same as the
API's, and with an external Postgres it must be named. */ -}}
{{- define "sortyard.kernel.database.secretName" -}}
{{- if .Values.postgres.enabled -}}
{{- include "sortyard.postgres.secretName" . -}}
{{- else -}}
{{- required "postgres.auth.existingSecret is required when kernel.enabled=true and postgres.enabled=false: the name of a Secret with key `password` for the external database" .Values.postgres.auth.existingSecret -}}
{{- end -}}
{{- end -}}

{{- define "sortyard.kernel.workers.namespace" -}}
{{- .Values.kernel.workers.namespace | default .Release.Namespace -}}
{{- end -}}

{{- /*
kernel.github.apps (SY-GITHUB-APP-PER-REPO): more GitHub Apps, each serving the repositories it
names (owner/name, or owner/* for an owner's every repository); every other repository is
served by the default App (kernel.github.appId). The value of SORTYARD_GITHUB_APPS, one entry
per App (sortyard.services.github_apps reads it), and each App's key mounted from its Secret
under /var/run/sortyard/github-apps/<name>/. Refused here as at the service's start: an App
without its id, key Secret or key, or a repository two Apps name (an exact name beats owner/*,
so only the same entry twice overlaps).
*/ -}}
{{- define "sortyard.github.apps" -}}
{{- $list := list }}
{{- $seen := dict }}
{{- $names := dict }}
{{- range .Values.kernel.github.apps }}
{{- $name := toString (required "kernel.github.apps[].name is required" .name) }}
{{- if or (not (regexMatch "^[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?$" $name)) (hasKey $names $name) }}
{{- fail (printf "kernel.github.apps: %q is not a unique name of lower-case letters, digits and dashes" $name) }}
{{- end }}
{{- $_ := set $names $name true }}
{{- $id := required (printf "kernel.github.apps[%s].appId is required: the id of the GitHub App" $name) .appId }}
{{- if not (kindIs "string" $id) }}{{- $id = int64 $id | toString }}{{- end }}
{{- $secret := required (printf "kernel.github.apps[%s].appKeySecret is required: the name of a Secret holding the App's private key" $name) .appKeySecret }}
{{- $key := "private-key.pem" }}
{{- if hasKey . "appKeySecretKey" }}
{{- $key = required (printf "kernel.github.apps[%s].appKeySecretKey is required: the key of the App's private key in its Secret" $name) .appKeySecretKey }}
{{- end }}
{{- if not .repositories }}
{{- fail (printf "kernel.github.apps[%s].repositories is required: the repositories the App serves" $name) }}
{{- end }}
{{- range .repositories }}
{{- if not (regexMatch "^[A-Za-z0-9_.-]+/([A-Za-z0-9_.-]+|\\*)$" .) }}
{{- fail (printf "kernel.github.apps[%s]: %q is not owner/name or owner/*" $name .) }}
{{- end }}
{{- if and (hasKey $seen (lower .)) (ne (get $seen (lower .)) $name) }}
{{- fail (printf "kernel.github.apps: %s is matched by two Apps: %s and %s" . (get $seen (lower .)) $name) }}
{{- end }}
{{- $_ := set $seen (lower .) $name }}
{{- end }}
{{- $list = append $list (dict "name" $name "app-id" $id "key-file" (printf "/var/run/sortyard/github-apps/%s/%s" $name $key) "repositories" .repositories) }}
{{- end }}
{{- toJson $list }}
{{- end -}}

{{- define "sortyard.github.appMounts" -}}
{{- range .Values.kernel.github.apps }}
- name: {{ printf "github-app-%s" .name }}
  mountPath: {{ printf "/var/run/sortyard/github-apps/%s" .name }}
  readOnly: true
{{- end }}
{{- end -}}

{{- define "sortyard.github.appVolumes" -}}
{{- range .Values.kernel.github.apps }}
{{- $key := .appKeySecretKey | default "private-key.pem" }}
- name: {{ printf "github-app-%s" .name }}
  secret:
    secretName: {{ .appKeySecret | toString | quote }}
    items:
      - key: {{ $key | toString | quote }}
        path: {{ $key | toString | quote }}
{{- end }}
{{- end -}}

{{- /*
The namespace credential values are kept in (R3: each value a Secret of its own, never
modified; src/sortyard/secrets/kubernetes.py). Only the API and the kernel have rights there.
*/ -}}
{{- define "sortyard.credentials.namespace" -}}
{{- .Values.kernel.credentials.namespace | default "sortyard-credentials" -}}
{{- end -}}
