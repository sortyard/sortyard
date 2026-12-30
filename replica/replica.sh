#!/usr/bin/env bash
# Sortyard local replica: the deployment's shape on a throwaway kind cluster, in one command.
#
#   ./replica/replica.sh up        check tools, create the cluster, build + load the image,
#                                  deploy the fake providers and the chart, then smoke-test
#   ./replica/replica.sh smoke     re-run the smoke test against a running replica
#   ./replica/replica.sh lane      admit two items and see each merged (the second with the
#                                  kernel pod deleted mid-item) against a running replica
#   ./replica/replica.sh console   the console's address and a one-hour token to sign in with
#                                  (`up` ends with it; only on the replica's own kind cluster)
#   ./replica/replica.sh forward   expose the API on localhost:8080 (foreground; Ctrl-C stops)
#   ./replica/replica.sh status    pods, jobs and the Helm release
#   ./replica/replica.sh logs [C]  follow a component's logs (default kernel; api, engine)
#   ./replica/replica.sh down      delete the cluster and everything in it
#   ./replica/replica.sh check     only check the prerequisites
#
# Published images, and any cluster (the install smoke test, docs/install.md):
#
#   SORTYARD_IMAGE=ghcr.io/sortyard/sortyard@sha256:...                         \
#   SORTYARD_REPLICA_WORKER_IMAGE=ghcr.io/sortyard/sortyard-replica-worker@sha256:... \
#   [SORTYARD_REPLICA_CONTEXT=<kube-context>] ./replica/replica.sh up
#
# With the two images given (each by digest, as `publish.yml` reports them) nothing is built or
# loaded: the cluster pulls them. With SORTYARD_REPLICA_CONTEXT also given, the replica goes into
# that existing cluster instead of a kind cluster, in its own namespace (default sortyard-smoke,
# which `up` creates and labels; `down` then uninstalls the release and deletes that namespace
# only, and refuses one `up` did not create). Its credential store gets a namespace of its own
# there too, <namespace>-credentials, made and labelled as that replica's credential store (a label
# value of its own, and the replica's namespace) and deleted by `down` with
# the release only when `up` made it, so an install's sortyard-credentials namespace and its
# credential Roles are never asked for. Docker and kind are then not needed; openssl is.
#
# What it deploys is charts/sortyard itself (with replica/values.yaml layered on): the API
# Deployment + Service, Postgres StatefulSet + Service + password Secret, the migration Job,
# the workflow engine server and the kernel service with its Role. Only the outside
# third-party provider is faked: GitHub, its API and its git hosting
# (replica/fake-github.yaml, behind a GitHub App key Secret made for the cluster). The lane's worker Jobs are real Jobs in the cluster, running
# the worker image: the Sortyard image plus a scripted agent (replica/worker/). Re-running `up`
# rebuilds the images and rolls out the change.
#
# Every kubectl/helm call is pinned to the replica's own context (kind-$CLUSTER): the script
# never touches whatever cluster your current kube-context points at.
#
# Environment: SORTYARD_REPLICA_CLUSTER (default sortyard), SORTYARD_REPLICA_NAMESPACE (default
# sortyard), SORTYARD_REPLICA_TIMEOUT (seconds per wait, default 300).
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
CLUSTER=${SORTYARD_REPLICA_CLUSTER:-sortyard}
# The cluster: the replica's own kind cluster, or (SORTYARD_REPLICA_CONTEXT) an existing one.
CONTEXT=${SORTYARD_REPLICA_CONTEXT:-}
if [[ -n $CONTEXT ]]; then
    KIND=false
    NAMESPACE=${SORTYARD_REPLICA_NAMESPACE:-sortyard-smoke}
    # The credential store's namespace (the chart's kernel.credentials.namespace): the replica's
    # own, never the sortyard-credentials of an install already in the cluster.
    CREDENTIALS_NAMESPACE=$NAMESPACE-credentials
else
    KIND=true
    CONTEXT=kind-$CLUSTER
    NAMESPACE=${SORTYARD_REPLICA_NAMESPACE:-sortyard}
fi
# Published images by digest (both or neither): nothing is built, the cluster pulls them.
PUBLISHED_IMAGE=${SORTYARD_IMAGE:-}
PUBLISHED_WORKER=${SORTYARD_REPLICA_WORKER_IMAGE:-}
# The label `up` puts on a namespace it creates in an existing cluster; `down` deletes only that.
# Its value is the namespace's role: "true" for the replica's own namespace, "credentials" for
# its credential store, which also carries OWNED_OF_LABEL naming the replica's namespace. On a
# kind cluster `up` made itself, the replica's namespace gets the value "local", which nothing
# else gives: it is what `console` needs to see before it issues a token.
OWNED_LABEL=sortyard.ai/replica
OWNED_OF_LABEL=sortyard.ai/replica-of
TIMEOUT=${SORTYARD_REPLICA_TIMEOUT:-300}
RELEASE=sortyard
IMAGE_REPO=ghcr.io/sortyard/sortyard
# The lane half: the worker image, the fake GitHub and what an item is admitted against.
WORKER_REPO=ghcr.io/sortyard/sortyard-replica-worker
GITHUB_APP_SECRET=sortyard-replica-github-app
GITHUB_CONFIGMAP=sortyard-replica-fake-github
GITHUB=sortyard-fake-github
LANE=replica
LANE_REPOSITORY=replica/app
# The workspace, project and role binding replica/bootstrap.toml declares.
LANE_WORKSPACE=ws-replica-lane
LANE_PROJECT=proj-replica
LANE_BINDING=rb-replica
# The accountable human the replica's break-glass operator tokens are issued for
# (SY-DEC-028 (4).3): `--issue-operator-token` is refused without one.
LANE_ON_BEHALF_OF=replica-operator
# How long the token `console` prints is good for, in seconds.
CONSOLE_TOKEN_TTL=3600

# Tool: minimum supported version, the version CI and this script are tested with, install docs.
KIND_MIN=0.20.0 KIND_TESTED=v0.25.0 KIND_URL=https://kind.sigs.k8s.io/docs/user/quick-start/#installation
KUBECTL_MIN=1.27.0 KUBECTL_TESTED=v1.31.4 KUBECTL_URL=https://kubernetes.io/docs/tasks/tools/
HELM_MIN=3.12.0 HELM_TESTED=v3.16.3 HELM_URL=https://helm.sh/docs/intro/install/
DOCKER_URL=https://docs.docker.com/get-docker/
CURL_URL=https://curl.se/download.html

say() { printf '==> %s\n' "$*"; }
die() { printf 'replica: %s\n' "$*" >&2; exit 1; }

usage() {
    sed -n '3,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    printf 'usage: %s {up|smoke|lane|console|forward|status|logs|down|check}\n' "$0" >&2
    exit 2
}

# The replica's own cluster, never the ambient kube-context.
k() { kubectl --context "$CONTEXT" --namespace "$NAMESPACE" "$@"; }
h() { helm --kube-context "$CONTEXT" --namespace "$NAMESPACE" "$@"; }

# version_ge A B: true when dotted version A >= B (leading "v" ignored).
version_ge() {
    local IFS=.
    local -a a b
    read -r -a a <<<"${1#v}"
    read -r -a b <<<"${2#v}"
    local i
    for i in 0 1 2; do
        local x=${a[i]:-0} y=${b[i]:-0}
        if ((10#$x > 10#$y)); then return 0; fi
        if ((10#$x < 10#$y)); then return 1; fi
    done
    return 0
}

semver() { grep -oE 'v?[0-9]+\.[0-9]+\.[0-9]+' | head -n 1; }

# check_prereqs: every problem is reported, then the script stops before changing anything.
check_prereqs() {
    local problems=0 v
    check_images || problems=$((problems + 1))
    if ! $KIND; then
        check_tool kubectl "$KUBECTL_MIN" "$KUBECTL_TESTED" "$KUBECTL_URL" version --client ||
            problems=$((problems + 1))
        check_tool helm "$HELM_MIN" "$HELM_TESTED" "$HELM_URL" version --short ||
            problems=$((problems + 1))
        local tool
        for tool in curl openssl; do
            if ! command -v "$tool" >/dev/null 2>&1; then
                echo "$tool: not found"
                problems=$((problems + 1))
            fi
        done
        if ((problems > 0)); then
            echo
            echo "replica: $problems prerequisite problem(s); nothing was changed."
            return 1
        fi
        say "prerequisites ok (existing cluster: context $CONTEXT, namespace $NAMESPACE)"
        return 0
    fi
    if [[ -n $PUBLISHED_IMAGE ]] && ! command -v openssl >/dev/null 2>&1; then
        echo "openssl: not found (it makes the fake GitHub's key with published images)"
        problems=$((problems + 1))
    fi
    if ! command -v docker >/dev/null 2>&1; then
        echo "docker: not found — install Docker ($DOCKER_URL)"
        problems=$((problems + 1))
    elif ! docker info >/dev/null 2>&1; then
        echo "docker: the daemon is not reachable (is Docker running, and may this user use it?)"
        problems=$((problems + 1))
    fi
    check_tool kind "$KIND_MIN" "$KIND_TESTED" "$KIND_URL" version || problems=$((problems + 1))
    check_tool kubectl "$KUBECTL_MIN" "$KUBECTL_TESTED" "$KUBECTL_URL" version --client ||
        problems=$((problems + 1))
    check_tool helm "$HELM_MIN" "$HELM_TESTED" "$HELM_URL" version --short ||
        problems=$((problems + 1))
    if ! command -v curl >/dev/null 2>&1; then
        echo "curl: not found — install curl ($CURL_URL)"
        problems=$((problems + 1))
    fi
    if ((problems > 0)); then
        echo
        echo "replica: $problems prerequisite problem(s); nothing was changed."
        echo "Tested with kind $KIND_TESTED, kubectl $KUBECTL_TESTED, helm $HELM_TESTED."
        return 1
    fi
    v=$(helm version --short 2>/dev/null | semver)
    say "prerequisites ok (helm $v; tested with kind $KIND_TESTED, kubectl $KUBECTL_TESTED, helm $HELM_TESTED)"
}

check_tool() {
    local tool=$1 min=$2 tested=$3 url=$4
    shift 4
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "$tool: not found — install $tool $tested (minimum v$min): $url"
        return 1
    fi
    local v
    v=$("$tool" "$@" 2>/dev/null | semver || true)
    if [[ -z $v ]]; then
        echo "$tool: could not read its version from '$tool $*'"
        return 1
    fi
    if ! version_ge "$v" "$min"; then
        echo "$tool: $tool v${v#v} is older than the minimum v$min — install $tested: $url"
        return 1
    fi
}

# check_images: the published images are both given, each by digest, or neither (and then the
# replica builds them, which only a kind cluster can be loaded with).
check_images() {
    local digest='^[^@[:space:]]+@sha256:[0-9a-f]{64}$'
    if [[ -z $PUBLISHED_IMAGE && -z $PUBLISHED_WORKER ]]; then
        $KIND && return 0
        echo "SORTYARD_REPLICA_CONTEXT needs SORTYARD_IMAGE and SORTYARD_REPLICA_WORKER_IMAGE"
        return 1
    fi
    if ! [[ $PUBLISHED_IMAGE =~ $digest && $PUBLISHED_WORKER =~ $digest ]]; then
        echo "SORTYARD_IMAGE and SORTYARD_REPLICA_WORKER_IMAGE must both name an image by digest"
        return 1
    fi
}

# namespace_state NS: "<role>|<replica-of>|<uid>" of NS (its sortyard.ai/replica and
# sortyard.ai/replica-of labels), or "absent" when the server says it is not found. Any other
# failure to read it stops the script: an unreadable namespace is never taken as a missing one.
namespace_state() {
    local out err
    err=$(mktemp)
    if out=$(k get namespace "$1" -o "jsonpath={.metadata.labels.sortyard\\.ai/replica}|{.metadata.labels.sortyard\\.ai/replica-of}|{.metadata.uid}" 2>"$err"); then
        rm -f "$err"
        printf '%s\n' "$out"
        return 0
    fi
    if grep -q '(NotFound)' "$err"; then
        rm -f "$err"
        echo absent
        return 0
    fi
    cat "$err" >&2
    rm -f "$err"
    die "could not read namespace $1"
}

# owns_namespace ROLE OF STATE: true when STATE (from namespace_state) is a namespace this
# script made for this replica in ROLE: the workload namespace ("true"), or the credential
# namespace ("credentials") of the replica whose namespace is OF. Each role has its own label
# value, so one replica's workload namespace is never taken as another's credential store, nor
# the other way round.
owns_namespace() {
    local role of uid
    IFS='|' read -r role of uid <<<"$3"
    [[ -n $uid && $role == "$1" ]] || return 1
    [[ $1 != credentials || $of == "$2" ]]
}

# create_labelled_namespace NS LABEL...: NS, made with its labels in one request, so no namespace
# is ever left unlabelled.
create_labelled_namespace() {
    local ns=$1
    shift
    say "creating namespace '$ns' in context $CONTEXT"
    k create namespace "$ns" --dry-run=client -o yaml |
        k label --local -f - "$@" -o yaml | k create -f - >/dev/null
}

# ensure_owned_namespace NS ROLE: NS exists, made by this script for this replica in ROLE (see
# owns_namespace), made here if missing; any other namespace of that name stops it.
ensure_owned_namespace() {
    local state labels=("$OWNED_LABEL=$2")
    [[ $2 == credentials ]] && labels+=("$OWNED_OF_LABEL=$NAMESPACE")
    state=$(namespace_state "$1")
    if [[ $state == absent ]]; then
        create_labelled_namespace "$1" "${labels[@]}"
        state=$(namespace_state "$1")
    fi
    owns_namespace "$2" "$NAMESPACE" "$state" ||
        die "namespace $1 exists and was not made by this script for this replica's $3: choose another (SORTYARD_REPLICA_NAMESPACE)"
}

ensure_cluster() {
    if ! $KIND; then
        ensure_owned_namespace "$NAMESPACE" true namespace
        ensure_owned_namespace "$CREDENTIALS_NAMESPACE" credentials "credential store"
        return 0
    fi
    if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
        # Whoever made it: a namespace made or found here is not labelled "local".
        say "kind cluster '$CLUSTER' exists"
        k create namespace "$NAMESPACE" --dry-run=client -o yaml | k apply -f - >/dev/null
    else
        say "creating kind cluster '$CLUSTER'"
        kind create cluster --name "$CLUSTER" --config "$ROOT/replica/kind.yaml" --wait "${TIMEOUT}s"
        create_labelled_namespace "$NAMESPACE" "$OWNED_LABEL=local"
    fi
}

# build_image: builds the one Sortyard image and tags it by content, so a rebuilt image rolls
# out (a fixed tag with pullPolicy IfNotPresent would keep the old one running).
build_image() {
    if [[ -n $PUBLISHED_IMAGE ]]; then
        IMAGE=$PUBLISHED_IMAGE
        WORKER_IMAGE=$PUBLISHED_WORKER
        say "published images (pulled by the cluster): $IMAGE and $WORKER_IMAGE"
        return 0
    fi
    say "building $IMAGE_REPO"
    docker build -q -t "$IMAGE_REPO:replica" "$ROOT" >/dev/null
    local id
    id=$(docker image inspect -f '{{.Id}}' "$IMAGE_REPO:replica")
    TAG=replica-${id#sha256:}
    TAG=${TAG:0:20}
    docker tag "$IMAGE_REPO:replica" "$IMAGE_REPO:$TAG"
    # The worker image: the Sortyard image plus the lane's agent (here a scripted one).
    docker build -q --build-arg BASE="$IMAGE_REPO:$TAG" -t "$WORKER_REPO:replica" \
        "$ROOT/replica/worker" >/dev/null
    id=$(docker image inspect -f '{{.Id}}' "$WORKER_REPO:replica")
    WORKER_TAG=replica-${id#sha256:}
    WORKER_TAG=${WORKER_TAG:0:20}
    IMAGE=$IMAGE_REPO:$TAG
    docker tag "$WORKER_REPO:replica" "$WORKER_REPO:$WORKER_TAG"
    say "loading $IMAGE_REPO:$TAG and $WORKER_REPO:$WORKER_TAG into the cluster"
    kind load docker-image "$IMAGE_REPO:$TAG" "$WORKER_REPO:$WORKER_TAG" --name "$CLUSTER" \
        >/dev/null
    worker_image_by_digest
}

# worker_image_by_digest: sets WORKER_IMAGE to the worker image as a lane must name it, by
# digest. There is no registry: the digest is the one the node's containerd holds the loaded
# image under, and the image is given that name there so a Job that asks for it finds it.
worker_image_by_digest() {
    local node digest
    node=$(kind get nodes --name "$CLUSTER" | head -n 1)
    digest=$(docker exec "$node" ctr --namespace=k8s.io images ls "name==$WORKER_REPO:$WORKER_TAG" |
        grep -oE 'sha256:[0-9a-f]{64}' | head -n 1 || true)
    [[ -n $digest ]] || die "the node does not hold $WORKER_REPO:$WORKER_TAG"
    WORKER_IMAGE="$WORKER_REPO@$digest"
    docker exec "$node" ctr --namespace=k8s.io images tag --force \
        "$WORKER_REPO:$WORKER_TAG" "$WORKER_IMAGE" >/dev/null
    # The runtime learns the new name from containerd a moment later.
    local _
    for _ in $(seq 1 30); do
        docker exec "$node" crictl inspecti "$WORKER_IMAGE" >/dev/null 2>&1 && break
        sleep 1
    done
    docker exec "$node" crictl inspecti "$WORKER_IMAGE" >/dev/null ||
        die "the node's runtime does not know $WORKER_IMAGE"
    say "worker image: $WORKER_IMAGE"
}

# deploy_fake_github: GitHub's API and git hosting, behind a GitHub App key made for this
# cluster. The key is made in a container (or with openssl) and piped into the Secret: it is
# never printed.
deploy_fake_github() {
    say "deploying the fake GitHub (API + git hosting)"
    # With published images the key is made here with openssl, so nothing pulls an image on
    # this host (the cluster may hold registry access this host lacks).
    if k get secret "$GITHUB_APP_SECRET" >/dev/null 2>&1; then
        :
    elif [[ -n $PUBLISHED_IMAGE ]]; then
        openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 2>/dev/null |
            k create secret generic "$GITHUB_APP_SECRET" --from-file=private-key.pem=/dev/stdin \
                >/dev/null
    else
        docker run --rm "$IMAGE" python -c '
import sys
from cryptography.hazmat.primitives import serialization as s
from cryptography.hazmat.primitives.asymmetric import rsa
key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
sys.stdout.write(key.private_bytes(
    s.Encoding.PEM, s.PrivateFormat.TraditionalOpenSSL, s.NoEncryption()).decode())
' | k create secret generic "$GITHUB_APP_SECRET" --from-file=private-key.pem=/dev/stdin \
            >/dev/null
    fi
    local files=("$ROOT/replica/fakes/fake_github_host.py" "$ROOT/tests/fake_github.py"
        "$ROOT/tests/contracts/github/fragment.json")
    # Server-side: the files are too large for the annotation a client-side apply keeps.
    k create configmap "$GITHUB_CONFIGMAP" "${files[@]/#/--from-file=}" \
        --dry-run=client -o yaml | k apply --server-side --force-conflicts -f - >/dev/null
    local sha
    sha=$(cat "${files[@]}" | cksum | cut -d ' ' -f 1)
    sed -e "s|__IMAGE__|$IMAGE|" -e "s|__FAKES_SHA__|$sha|" \
        "$ROOT/replica/fake-github.yaml" | k apply -f - >/dev/null
    k rollout status "deployment/$GITHUB" --timeout="${TIMEOUT}s"
}

# retire_fake_providers: a replica made before SY-DEC-027 has the fake Plane and pass log,
# applied with kubectl (not Helm), so an upgrade leaves them running. Delete them by name, in
# this namespace only; on a replica that never had them this changes nothing.
retire_fake_providers() {
    k delete deployment/sortyard-fake-providers service/sortyard-fake-providers \
        configmap/sortyard-replica-fakes configmap/sortyard-replica-lanes \
        secret/sortyard-replica-plane-read --ignore-not-found >/dev/null
}

deploy_chart() {
    say "installing charts/sortyard as release '$RELEASE' (namespace $NAMESPACE)"
    # Helm returns once the post-install/upgrade migration Job has finished.
    # The lane capability file names the worker image by the digest the cluster holds.
    local lane_file
    lane_file=$(mktemp)
    sed "s|__WORKER_IMAGE__|$WORKER_IMAGE|g" "$ROOT/replica/lane.toml" >"$lane_file"
    local image_values
    if [[ -n $PUBLISHED_IMAGE ]]; then
        image_values=(--set image.repository="${IMAGE%@*}" --set image.digest="${IMAGE#*@}")
    else
        image_values=(--set image.tag="$TAG")
    fi
    # In an existing cluster the credential store is the replica's own namespace, which `up`
    # made and labelled (so the chart does not make it, and `down` can delete it).
    local credential_values=()
    if ! $KIND; then
        credential_values=(--set "kernel.credentials.namespace=$CREDENTIALS_NAMESPACE"
            --set kernel.credentials.createNamespace=false)
    fi
    h upgrade --install "$RELEASE" "$ROOT/charts/sortyard" \
        -f "$ROOT/replica/values.yaml" \
        "${image_values[@]}" \
        ${credential_values[@]+"${credential_values[@]}"} \
        --set-file "kernel.lanes.$LANE=$lane_file" \
        --timeout "${TIMEOUT}s"
    rm -f "$lane_file"
    k rollout status "statefulset/$RELEASE-postgres" --timeout="${TIMEOUT}s"
    k rollout status "deployment/$RELEASE-api" --timeout="${TIMEOUT}s"
    # The engine server starts once its schema Job has made the databases ready; the Job ends
    # once the server answers and the namespace exists.
    k rollout status "deployment/$RELEASE-engine" --timeout="${TIMEOUT}s"
    k wait --for=condition=complete job \
        --selector app.kubernetes.io/component=engine-schema --timeout="${TIMEOUT}s"
    # The kernel's pod waits for the engine, then serves.
    k rollout status "deployment/$RELEASE-kernel" --timeout="${TIMEOUT}s"
}

psql_value() {
    k exec "statefulset/$RELEASE-postgres" -- psql -X -q -tA -U sortyard sortyard -c "$1"
}

# forwarded_port LOG: the local port kubectl port-forward says it listens on, or nothing. Only its
# success line counts: its errors name addresses too (the port it could not bind, the API server).
forwarded_port() {
    sed -n 's/^Forwarding from 127\.0\.0\.1:\([0-9][0-9]*\) -> .*/\1/p' "$1" | head -n 1
}

# start_forward SVC PORT: port-forward to a free local port; sets FORWARD_PORT, FORWARD_PID.
start_forward() {
    local log
    log=$(mktemp)
    # exec: $! must be kubectl itself, not a subshell that would orphan it when killed.
    (exec kubectl --context "$CONTEXT" --namespace "$NAMESPACE" port-forward "svc/$1" ":$2") \
        >"$log" 2>&1 &
    FORWARD_PID=$!
    local _
    for _ in $(seq 1 50); do
        FORWARD_PORT=$(forwarded_port "$log")
        [[ -n $FORWARD_PORT ]] && break
        if ! kill -0 "$FORWARD_PID" 2>/dev/null; then
            cat "$log" >&2
            die "port-forward to svc/$1 failed"
        fi
        sleep 0.2
    done
    rm -f "$log"
    [[ -n $FORWARD_PORT ]] || die "port-forward to svc/$1 did not start"
}

stop_forward() { kill "$FORWARD_PID" 2>/dev/null || true; wait "$FORWARD_PID" 2>/dev/null || true; }

smoke() {
    say "smoke: API through its Service (port-forward, as docs/develop.md's quickstart does)"
    start_forward "$RELEASE-api" 8080
    local api="http://127.0.0.1:$FORWARD_PORT" ready info
    trap stop_forward EXIT
    curl -fsS "$api/healthz" >/dev/null || die "GET /healthz failed"
    ready=$(curl -fsS "$api/readyz") || die "GET /readyz is not ready"
    [[ $ready == *'"database": "ok"'* ]] || die "GET /readyz: $ready"
    info=$(curl -fsS "$api/v1/info") || die "GET /v1/info failed"
    for service in api context-assembler eval-runner integrator sensor-runner; do
        [[ $info == *"\"$service\""* ]] || die "GET /v1/info does not list $service: $info"
    done
    stop_forward
    trap - EXIT
    echo "    /healthz ok, /readyz $ready"
    echo "    /v1/info $info"

    say "smoke: migrations applied by the chart's Job"
    local migrations
    migrations=$(psql_value "SELECT count(*) FROM sortyard.schema_migration")
    ((migrations > 0)) || die "no migrations recorded in sortyard.schema_migration"
    echo "    $migrations migration(s) recorded"

    say "smoke: the workflow engine server answers the API pod, on the schema its Job made"
    local schema_for engine
    schema_for=$(k exec "statefulset/$RELEASE-postgres" -- \
        psql -X -q -tA -U sortyard temporal -c "SELECT server_version FROM sortyard_engine_schema")
    [[ -n $schema_for ]] || die "the engine schema Job recorded no schema version"
    # From the API's own pod, through sortyard.engine, at the address the chart gave it: an
    # unknown workflow is refused by name only by a server that has its namespace and its store.
    engine=$(k exec -i "deployment/$RELEASE-api" -- python - <<'PY'
import asyncio, os
from sortyard.engine import Engine, WorkflowNotFound

async def main() -> None:
    target = os.environ["SORTYARD_ENGINE_TARGET"]
    engine = await Engine.connect(target)
    try:
        await engine.recorded("replica-smoke-no-such-workflow")
    except WorkflowNotFound:
        print(f"engine at {target} answered")

asyncio.run(main())
PY
    ) || die "the API pod could not reach the engine server"
    [[ $engine == *answered ]] || die "the engine server did not answer as expected: $engine"
    echo "    $engine; schema ready for server $schema_for"

    say "smoke: the kernel is rolled out and running on the engine"
    k rollout status "deployment/$RELEASE-kernel" --timeout="${TIMEOUT}s"
    local served
    served=$(k get deployment "$RELEASE-kernel" -o jsonpath='{.status.availableReplicas}')
    [[ $served == 1 ]] || die "the kernel has ${served:-0} available replica(s), not 1"
    echo "    kernel: $served available replica"

    say "smoke: an operator made by sortyard-api --bootstrap reads through the API's own door"
    bootstrap
    local read
    read=$(api_read "/v1/workspaces/$LANE_WORKSPACE/item-projects")
    echo "    $read"
    say "replica is up and smoke-tested"
}

item_state() {
    psql_value "SELECT coalesce(state, '') FROM sortyard.item
        WHERE workspace_id = '$LANE_WORKSPACE' AND id = '$1'"
}

# lane_diagnostics ITEM: what a failed wait leaves to read.
lane_diagnostics() {
    {
        echo "--- item $1: the states it entered"
        psql_value "SELECT sequence, state, cause, coalesce(detail::text, '') FROM sortyard.item_run
            WHERE workspace_id = '$LANE_WORKSPACE' AND item_id = '$1' ORDER BY sequence" || true
        echo "--- probe results"
        psql_value "SELECT need, passed, output FROM sortyard.probe_result
            WHERE workspace_id = '$LANE_WORKSPACE' AND item_id = '$1'" || true
        echo "--- jobs and pods"
        k get jobs,pods -o wide || true
        echo "--- kernel"
        k logs "deployment/$RELEASE-kernel" --all-containers --tail=80 || true
        echo "--- worker pods"
        k logs --selector app.kubernetes.io/managed-by=sortyard --all-containers --prefix \
            --tail=30 || true
        echo "--- fake GitHub"
        k logs "deployment/$GITHUB" --tail=40 || true
    } >&2
}

# wait_item ITEM STATE: until the item is in STATE.
wait_item() {
    local state="" _
    for _ in $(seq 1 $((TIMEOUT / 2))); do
        state=$(item_state "$1")
        [[ $state == "$2" ]] && return 0
        sleep 2
    done
    lane_diagnostics "$1"
    die "item $1 is in state '${state:-none}', not '$2', after ${TIMEOUT}s"
}

# bootstrap: the workspace, project, operator and role binding of replica/bootstrap.toml, made
# by the API service's own command (safe to run again: it creates only what is missing).
bootstrap() {
    local out
    out=$(k exec -i "deployment/$RELEASE-api" -- sortyard-api --bootstrap - \
        <"$ROOT/replica/bootstrap.toml" 2>&1) || die "sortyard-api --bootstrap failed: $out"
    printf '%s\n' "$out" | sed 's/^/    /'
}

admit() {
    local out
    out=$(k exec -i "deployment/$RELEASE-api" -- python - "$1" "$LANE_REPOSITORY" "$LANE" \
        "$LANE_WORKSPACE" "$LANE_PROJECT" "$LANE_BINDING" "$LANE_ON_BEHALF_OF" \
        <"$ROOT/replica/admit.py" 2>&1) || die "the API did not admit item $1: $out"
}

# api_read PATH: GET PATH through the API as the bootstrap's operator (replica/read.py), from
# the API pod; prints "200 <reply>", or fails.
api_read() {
    local out
    out=$(k exec -i "deployment/$RELEASE-api" -- python - "$1" "$LANE_BINDING" "$LANE_ON_BEHALF_OF" \
        <"$ROOT/replica/read.py" 2>&1) || die "the API did not answer GET $1: $out"
    printf '%s' "$out"
}

# merged_via_api ITEM: the API reports the item merged, as an operator reads it.
merged_via_api() {
    local item
    item=$(api_read "/v1/workspaces/$LANE_WORKSPACE/items/$1")
    [[ $item == *'"state": "merged"'* ]] || die "the API does not report $1 merged: $item"
    echo "    $1 merged through the API"
    # I123: the evidence is the pull request's CI, not a proof of the worker's: the item went
    # through checking on its way to the merge.
    local runs
    runs=$(api_read "/v1/workspaces/$LANE_WORKSPACE/items/$1/runs")
    [[ $runs == *'"state": "checking"'* ]] ||
        die "$1 merged without passing through checking (CI): $runs"
    echo "    $1 went through CI (checking)"
}

# github_get PATH: a GET of the fake GitHub's own report (no credential), through its Service.
github_get() {
    local out
    start_forward "$GITHUB" 8080
    trap stop_forward EXIT
    out=$(curl -fsS "http://127.0.0.1:$FORWARD_PORT$1") || die "fake GitHub: GET $1 failed"
    stop_forward
    trap - EXIT
    printf '%s' "$out"
}

# admission_branch ITEM: the branch the item's admission pushes to, sy/<item>@a<admission>
# (lane.github.branch_of; sortyard/<item> before #387), where <admission> is its admission's
# sequence number (item.position). When the item has a push record, the latest one must name
# exactly that branch. The product writes push records only for a stay whose run is bound to a
# workspace member (credential_precedence.record_worker_acts); the replica's operator is a
# bootstrap operator and no member, so its items' runs are unbound and they have none. Then the
# item must have no run binding either: a bound item with no push record, or a record naming
# no branch or another one, fails the smoke.
admission_branch() {
    local position records bound pushed branch
    position=$(psql_value "SELECT i.position FROM sortyard.item AS i
        WHERE i.workspace_id = '$LANE_WORKSPACE' AND i.id = '$1'")
    [[ $position =~ ^[0-9]+$ ]] || die "item $1 has no admission position: '$position'"
    branch="sy/$1@a$position"
    records=$(psql_value "SELECT count(*) FROM sortyard.audit_log
        WHERE workspace_id = '$LANE_WORKSPACE' AND action = 'push'
          AND doc -> 'object' ->> 'kind' = 'item' AND doc -> 'object' ->> 'id' = '$1'")
    [[ $records =~ ^[0-9]+$ ]] || die "item $1's push records cannot be counted: '$records'"
    if ((records == 0)); then
        bound=$(psql_value "SELECT count(*) FROM sortyard.run_binding
            WHERE workspace_id = '$LANE_WORKSPACE' AND item_id = '$1'")
        [[ $bound == 0 ]] ||
            die "item $1 has a bound run ($bound) but no push record, not its admission's $branch"
        printf '%s' "$branch"
        return
    fi
    pushed=$(psql_value "SELECT coalesce(doc -> 'after' ->> 'branch', '') FROM sortyard.audit_log
        WHERE workspace_id = '$LANE_WORKSPACE' AND action = 'push'
          AND doc -> 'object' ->> 'kind' = 'item' AND doc -> 'object' ->> 'id' = '$1'
        ORDER BY recorded_at DESC LIMIT 1")
    [[ $pushed == "$branch" ]] ||
        die "item $1's latest push record names branch '$pushed', not its admission's $branch"
    printf '%s' "$branch"
}

# merged_on_github ITEM: the item's pull request, on its admission's branch, is merged, and its
# head is the commit the worker Job pushed over git.
merged_on_github() {
    local pull branch
    branch=$(admission_branch "$1") || exit 1
    # The branch holds '/' and '@': sent percent-encoded, as a query value.
    branch=${branch//\//%2F}
    pull=$(github_get "/_fake/pull?repository=$LANE_REPOSITORY&branch=${branch//@/%40}")
    [[ $pull == *'"merged": true'* && $pull == *'"pushed": true'* ]] ||
        die "item $1 is merged in Sortyard but not on the fake GitHub: $pull"
    echo "    $1 merged: $pull"
}

# active_worker_jobs: how many worker Jobs have a pod that has not ended.
active_worker_jobs() {
    k get jobs --selector app.kubernetes.io/managed-by=sortyard \
        -o jsonpath='{range .items[*]}{.status.active}{"\n"}{end}' | grep -c '^[1-9]' || true
}

# lane: the kernel takes an item from admitted to merged on the engine on Postgres, through
# real worker Jobs and the fake GitHub; and again with the kernel pod deleted mid-item.
lane() {
    local run first second state active pod
    run=$(date +%s)
    first="replica-$run-a" second="replica-$run-b"

    say "lane: sortyard-api --bootstrap makes the workspace, project and first operator"
    bootstrap

    say "lane: admit $first through the API and see it merged"
    admit "$first"
    wait_item "$first" merged
    merged_via_api "$first"
    merged_on_github "$first"

    say "lane: admit $second, delete the kernel pod while its build Job runs, see it merged"
    admit "$second"
    wait_item "$second" building
    # Mid-item means: the item is in `building` and its build Job is running in the cluster at
    # the moment the kernel pod is deleted. Both are read first, and the run fails otherwise.
    local _
    for _ in $(seq 1 30); do
        active=$(active_worker_jobs)
        ((active > 0)) && break
        sleep 1
    done
    pod=$(k get pods --selector app.kubernetes.io/component=kernel -o name)
    state=$(item_state "$second")
    active=$(active_worker_jobs)
    [[ $state == building ]] && ((active > 0)) ||
        die "item $second is in '$state' with $active worker Job(s) running: not mid-build"
    k delete "$pod" --wait=false >/dev/null
    echo "    deleted $pod with $second in '$state' (worker Jobs running: $active)"
    for _ in $(seq 1 "$TIMEOUT"); do
        k get "$pod" >/dev/null 2>&1 || break
        sleep 1
    done
    k rollout status "deployment/$RELEASE-kernel" --timeout="${TIMEOUT}s"
    [[ $(k get pods --selector app.kubernetes.io/component=kernel -o name) != "$pod" ]] ||
        die "the kernel pod was not replaced"
    wait_item "$second" merged
    merged_via_api "$second"
    merged_on_github "$second"

    say "lane: both items ran as workflows the engine stored in Postgres"
    local prefix="item:${#LANE_WORKSPACE}:$LANE_WORKSPACE" stored=0 _
    for _ in $(seq 1 15); do
        stored=$(k exec "statefulset/$RELEASE-postgres" -- \
            psql -X -q -tA -U sortyard temporal_visibility -c "SELECT count(*)
            FROM executions_visibility WHERE workflow_id IN ('$prefix:$first', '$prefix:$second')")
        [[ $stored == 2 ]] && break
        sleep 2
    done
    [[ $stored == 2 ]] || die "the engine's Postgres holds $stored of the 2 item workflows"
    echo "    engine: $stored item workflows in Postgres (temporal_visibility)"

    say "lane: the kernel and the workers stayed inside GitHub's published API"
    local report
    report=$(github_get /_fake/state)
    [[ $report == *'"violations": []'* ]] || die "the fake GitHub recorded violations: $report"
    [[ $report != *'"pushes": 0'* ]] || die "no worker pushed over git: $report"
    echo "    $report"
    say "lane: two items merged, the second across a kernel pod deletion"
}

# stop_console_forward: ends the port-forward `console` left running, if there is one: this
# user's kubectl with exactly the arguments console_forward gives it.
stop_console_forward() {
    if pkill -u "$(id -u)" -f -- \
        "^kubectl --context $CONTEXT --namespace $NAMESPACE port-forward --address 127.0.0.1 svc/$RELEASE-api " \
        2>/dev/null; then
        sleep 1 # its port is free once it has ended
    fi
}

# console_forward LOCAL: forward 127.0.0.1:LOCAL (empty: a free port) to the API, and leave it
# running after this script ends; sets FORWARD_PORT, or fails when the port cannot be had or
# Sortyard does not answer on it.
console_forward() {
    local log pid info _
    log=$(mktemp)
    FORWARD_PORT=
    (exec nohup kubectl --context "$CONTEXT" --namespace "$NAMESPACE" port-forward \
        --address 127.0.0.1 "svc/$RELEASE-api" "$1:8080") >"$log" 2>&1 </dev/null &
    pid=$!
    for _ in $(seq 1 50); do
        FORWARD_PORT=$(forwarded_port "$log")
        [[ -n $FORWARD_PORT ]] && break
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.2
    done
    rm -f "$log"
    # The token is pasted into what answers here: it must be Sortyard, through this very kubectl.
    if [[ -n $FORWARD_PORT ]] &&
        info=$(curl --noproxy '*' -fsS --max-time 10 "http://127.0.0.1:$FORWARD_PORT/v1/info") &&
        [[ $info == *'"name": "sortyard"'* ]] && kill -0 "$pid" 2>/dev/null; then
        return 0
    fi
    kill "$pid" 2>/dev/null || true
    return 1
}

# in_ci: true when a CI system runs this script (they set CI; GitHub Actions also its own name).
in_ci() {
    [[ ${GITHUB_ACTIONS:-} == true ]] && return 0
    case "${CI:-}" in "" | 0 | false) return 1 ;; esac
}

# console_refusal: why no operator token may be issued and printed here; nothing when one may.
# One may only for a replica `up` made on a kind cluster it made itself, which the "local" label
# on its namespace shows (the context's name does not: a cluster of that name may be anyone's),
# and never into a CI log, which others can read while the token lives.
console_refusal() {
    local state
    if ! $KIND; then
        echo "the replica is in an existing cluster ($CONTEXT), not on its own kind cluster"
        return 0
    fi
    if in_ci; then
        echo "this is a CI run, whose log would keep the token"
        return 0
    fi
    state=$(namespace_state "$NAMESPACE") || exit 1
    if [[ $state == absent ]]; then
        echo "there is no namespace $NAMESPACE in $CONTEXT: is the replica up? (./replica/replica.sh up)"
        return 0
    fi
    owns_namespace local "" "$state" ||
        echo "namespace $NAMESPACE in $CONTEXT is not a replica that up made on a kind cluster of its own, but in an existing cluster (for one with a console: SORTYARD_REPLICA_CLUSTER=<new name> ./replica/replica.sh up)"
}

# console: the console's address and a short-lived token for the replica's operator, unless
# console_refusal says why not.
console() {
    local token why
    why=$(console_refusal) || exit 1
    [[ -z $why ]] || die "no console token was issued: $why"
    token=$(k exec "deployment/$RELEASE-api" -- sortyard-api \
        --issue-operator-token "$LANE_BINDING" --on-behalf-of "$LANE_ON_BEHALF_OF" \
        --ttl "$CONSOLE_TOKEN_TTL") ||
        die "no token for the replica's operator: is the replica up? (./replica/replica.sh up)"
    stop_console_forward
    # 8080, or a free port when something else has it.
    console_forward 8080 || console_forward "" || die "port-forward to svc/$RELEASE-api failed"
    say "the console, with the items the replica merged"
    echo "    address: http://127.0.0.1:$FORWARD_PORT/console/"
    echo "    token:   $token"
    echo "    To sign in, open the address, paste the token into \"API token\" and press \"Sign in\"."
    echo "    The token lasts an hour; ./replica/replica.sh console prints a new one."
}

forward() {
    if $KIND; then stop_console_forward; fi
    say "API on http://localhost:8080 (Ctrl-C stops)"
    k port-forward "svc/$RELEASE-api" 8080:8080
}

logs() { k logs -f "deployment/$RELEASE-${1:-kernel}" --all-containers; }

status() {
    h status "$RELEASE" || true
    k get pods,jobs,services
}

up() {
    check_prereqs || exit 1
    ensure_cluster
    build_image
    retire_fake_providers
    deploy_fake_github
    deploy_chart
    smoke
    lane
    local why
    why=$(console_refusal) || exit 1
    if [[ -z $why ]]; then
        console
    else
        say "no console token was issued: $why"
    fi
    cat <<EOF

Next:
  ./replica/replica.sh logs                          # follow the kernel
  ./replica/replica.sh up                            # after a change: rebuild + roll out
  ./replica/replica.sh down                          # delete it all
EOF
}

# delete_namespace NS UID: delete NS only if it is still the namespace with UID.
delete_namespace() {
    printf '{"kind":"DeleteOptions","apiVersion":"v1","preconditions":{"uid":"%s"}}' "$2" |
        k delete --raw "/api/v1/namespaces/$1" -f - >/dev/null
    k wait --for=delete "namespace/$1" --timeout="${TIMEOUT}s" >/dev/null 2>&1 || true
}

down() {
    if ! $KIND; then
        # Both namespaces are read (role, owner and uid) before anything is deleted, and each
        # delete is bound to the uid read: a namespace of the same name made in the meantime is
        # not the one deleted. A namespace already gone is skipped, so a `down` that stopped
        # part way is run again to finish; one that cannot be read stops it.
        local ws cred
        ws=$(namespace_state "$NAMESPACE")
        cred=$(namespace_state "$CREDENTIALS_NAMESPACE")
        if [[ $ws != absent ]]; then
            owns_namespace true "$NAMESPACE" "$ws" ||
                die "namespace $NAMESPACE was not made by this script: not deleting it"
        fi
        local delete_cred=false
        if [[ $cred != absent ]]; then
            if owns_namespace credentials "$NAMESPACE" "$cred"; then
                delete_cred=true
            else
                say "namespace $CREDENTIALS_NAMESPACE was not made by this script for this replica: not deleting it"
            fi
        fi
        [[ $ws != absent ]] || $delete_cred ||
            die "namespace $NAMESPACE not found: nothing to delete"
        if [[ $ws != absent ]]; then
            say "uninstalling release '$RELEASE' (namespace $NAMESPACE, context $CONTEXT)"
            h uninstall "$RELEASE" --wait >/dev/null 2>&1 || true
        fi
        if $delete_cred; then
            say "deleting credential namespace '$CREDENTIALS_NAMESPACE'"
            delete_namespace "$CREDENTIALS_NAMESPACE" "${cred##*|}"
        fi
        if [[ $ws != absent ]]; then
            say "deleting namespace '$NAMESPACE'"
            delete_namespace "$NAMESPACE" "${ws##*|}"
        fi
        return 0
    fi
    command -v kind >/dev/null 2>&1 || die "kind: not found ($KIND_URL)"
    stop_console_forward
    say "deleting kind cluster '$CLUSTER'"
    kind delete cluster --name "$CLUSTER"
}

case "${1:-}" in
    up) up ;;
    smoke) smoke ;;
    lane) lane ;;
    console) console ;;
    forward) forward ;;
    status) status ;;
    logs) logs "${2:-}" ;;
    down) down ;;
    check) check_prereqs ;;
    *) usage ;;
esac
