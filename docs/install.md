# Installing Sortyard on a Kubernetes cluster

This installs the whole of Sortyard on **one** Kubernetes cluster: the API, its Postgres, the
schema migrations, the workflow engine on that Postgres, the kernel, and the worker Jobs the
kernel launches. Everything comes from this repository and public images; no cloud service,
operator, external secret store or private registry is needed.

The local replica (`./replica/replica.sh up`, README "Quickstart") is the same chart on a
throwaway kind cluster. This page is for a cluster you keep.

## What gets installed

One Helm release in one namespace (`charts/sortyard`, every setting in its `values.yaml`):

| Part | What | Values |
|---|---|---|
| API | Deployment + ClusterIP Service on port 8080 | `api.*` |
| Postgres | StatefulSet with one PersistentVolumeClaim, and a generated password Secret | `postgres.*` (or an existing server: `postgres.enabled=false`) |
| Migrations | A Job after every install and upgrade | `migrations.*` |
| Workflow engine | Temporal server Deployment + Service, and its schema Job, on the same Postgres | `engine.*` |
| Kernel | Deployment, ServiceAccount, and a Role in the worker namespace for its Jobs | `kernel.*` |
| Worker Jobs | Made by the kernel, one per build, fix or review, in the worker namespace | `kernel.worker.*`, `kernel.workers.*` |
| Red-main observer (optional) | Deployment | `redMain.*` |

Every object is namespaced, except that the kubernetes credential store (the default,
`kernel.credentialStore`) adds a cluster-scoped ValidatingAdmissionPolicy and its binding (see
"Credential-store admission" below). The shadow conductor (`shadow.*`) is a
migration tool for the legacy driver and stays off.

## Prerequisites

- **A conformant Kubernetes cluster**, 1.30 or newer with the kubernetes credential store (it needs
  ValidatingAdmissionPolicy, and an installer allowed to create cluster-scoped
  `admissionregistration.k8s.io` objects), 1.27 or newer with another `kernel.credentialStore`: k3s, kind, kubeadm or a managed one.
  About 2 CPU and 4 GiB of memory free for Sortyard itself, plus what the worker Jobs of your
  lanes need while they run.
- **A default StorageClass** (k3s ships `local-path`), or set `postgres.persistence.storageClass`.
  Or an existing Postgres 16 server: `postgres.enabled=false`, `postgres.external.host`,
  `postgres.auth.existingSecret`; its user needs `CREATEDB` for the engine's two databases
  (or create them and set `engine.database.create=false`).
- **Egress** from the cluster to `ghcr.io` and `docker.io` (images), `api.github.com` and
  `github.com` (the kernel and the workers), and whatever your agent calls (for example a
  model API). A cluster with no Internet route can mirror the images and set
  `image.repository`, `postgres.image`, `engine.image` and `engine.toolsImage`.
- **On your workstation:** `kubectl` and Helm 3.12 or newer, and a clone of this repository.
- **A GitHub App** installed on every repository a lane works in, with the repository
  permissions *Contents: read and write*, *Pull requests: read and write*, *Checks: read*,
  *Actions: read* (the red-main observer) and *Workflows: read and write* (only for a
  repository a lane declares `workflow-files = true` for). Note its App id and download a
  private key.
- **A worker image** for each lane: the Sortyard image plus your agent command (README,
  "Worker image"). The smoke test below uses the published replica worker, whose agent is a
  script.

## Images

The `publish` workflow pushes, for every commit on `main`:

- `ghcr.io/sortyard/sortyard:<commit>`: every Sortyard service, and the base of a worker image;
- `ghcr.io/sortyard/sortyard-replica-worker:<commit>`: that image plus the replica's scripted
  agent, for the smoke test.

Name both by digest. The digests are in the summary of the publish run of the commit you
install (Actions, `publish`), or read them with
`docker buildx imagetools inspect ghcr.io/sortyard/sortyard:<commit>`.

**Both must be pullable by your cluster.** They are meant to be public, and the `publish` run
checks that by pulling each back with no credential; its summary reports both digests only when
that passed. Until an admin of the GitHub organisation has made the packages public (GHCR makes
a new package private), that run fails at its pull. Then either wait for that, or give the
cluster read access to ghcr.io (an image pull Secret for the Sortyard pods in `imagePullSecrets`
and on the worker Jobs' service account, or a registry credential in the nodes' container
runtime) and take the digests from `docker buildx imagetools inspect` with your own login. The engine and
Postgres images are the upstream ones the chart pins.

## Secrets

Create each Secret yourself, in the release namespace, from a file only you can read (`chmod
600`), before the install. Nothing else in the install is a credential, and the chart never
reads a credential from values.

| Secret (name is yours) | Key | What | Named in |
|---|---|---|---|
| `sortyard-github-app` | `private-key.pem` | The GitHub App's private key (PEM) | `kernel.github.appKeySecret` (and `appKeySecretKey` for another key) |
| One per lane secret, e.g. `claude-code-oauth-token` | e.g. `CLAUDE_CODE_OAUTH_TOKEN` | A credential a lane declares under `[[secrets]]`, given to its agent | `kernel.worker.secrets` (by default the Secret is the lane secret's name in lower case with dashes, and the key is the name) |
| Postgres password (optional) | `password` | Only for `postgres.auth.existingSecret`; otherwise the chart generates one and keeps it across upgrades | `postgres.auth.existingSecret` |
| Engine database password (optional) | `password` | Only for an engine on its own external server | `engine.database.existingSecret` |
| Worker cluster access (optional) | `server`, `token`, `ca.crt` | Only when worker Jobs run in another cluster | `kernel.workers.clusterSecret` |
| API credential-store access | `server`, `token`, `ca.crt` | Required when worker Jobs run in another cluster and the credential store is kubernetes (`kernel.credentialStore`); its token may only get, update and delete the four `sortyard-credential-*` Secrets and create Secrets (a create cannot be limited by name), in the worker namespace; the worker cluster must enforce the admission policy below | `kernel.workers.apiClusterSecret` |
| Image pull secret (optional) | `.dockerconfigjson` | Only for a private mirror or a private worker image | `imagePullSecrets` (Sortyard pods); the worker Jobs' service account |

```sh
kubectl create namespace sortyard
umask 077
kubectl -n sortyard create secret generic sortyard-github-app \
  --from-file=private-key.pem=./github-app.pem
kubectl -n sortyard create secret generic claude-code-oauth-token \
  --from-file=CLAUDE_CODE_OAUTH_TOKEN=./claude-code-oauth-token
```

`--from-file` keeps the value off the command line and out of your shell history.

### Credential-store admission

The API can create Secrets (a create cannot be limited by name in RBAC), so admission confines it
to the four Opaque `sortyard-credential-*` Secrets; without that it could create a
`kubernetes.io/service-account-token` Secret for another service account and read the token.
A same-cluster install renders the policy and binding itself, as pre-install/pre-upgrade hooks
(named `<release>-api-<namespace>-credential-secrets`, applied before the API is granted anything;
helm leaves them after an uninstall, so delete them then). When worker Jobs run in another cluster
you must create the same policy there **before** giving the API token create permission: a
ValidatingAdmissionPolicy (`failurePolicy: Fail`, CREATE and UPDATE on `secrets`, `matchCondition`
that `request.userInfo.username` is the API identity of the apiClusterSecret token), validations
that `object.metadata.name` is one of `sortyard-credential-byos-claude`, `-byos-codex`,
`-byok-anthropic`, `-byok-openai` and that `object.type` is absent or `Opaque`, and a binding with
`validationActions: ["Deny"]` for the worker namespace. `helm template` of a same-cluster release
shows the exact objects. Without it, do not grant create.

## Lanes and their checks

A lane is a capability file (format: `src/sortyard/kernel/lane_example.toml`) given as a value,
`kernel.lanes.<name>`. It names the lane's repositories, the checks a pull request there must
pass before review and merge, its worker image by digest, its secrets and services, and its
**runner pool** (`runner-pool`).

Sortyard does not run a lane's checks. The checks are the GitHub Actions workflows (or other
check runs) of the lane's repositories; the kernel reads their results through the GitHub App.
Where they run is decided by each workflow's `runs-on`, and `runner-pool` is the name of that
pool, for the operator and for the preflight probe. Two choices that need nothing else:

- **GitHub-hosted runners.** The workflows say `runs-on: ubuntu-latest`. Set
  `runner-pool = "github-hosted"`. Nothing runs in your cluster.
- **Runners in this cluster.** Install GitHub's Actions Runner Controller and a runner scale set
  for the repositories or their organisation (see GitHub's documentation for "Actions Runner
  Controller"); the workflows say `runs-on: <scale set name>`. Set `runner-pool` to that name.

A check that names a pool with no runner never reports, and the lane's items wait in `checking`
until the state's limit and its decision. The preflight probe for `runner-pool` checks that the
cluster answers for Jobs; it does not see GitHub's runners, so check that a runner of the pool
is online (the repository's or organisation's Settings, Actions, Runners) when you set it.

## Install

A values file for the release, e.g. `sortyard-values.yaml` (every key is in
`charts/sortyard/values.yaml`, with what it does):

```yaml
image:
  repository: ghcr.io/sortyard/sortyard
  digest: sha256:<the digest of the commit you install>

engine:
  enabled: true

kernel:
  enabled: true
  github:
    appId: "<App id>"
    appKeySecret: sortyard-github-app
  worker:
    agents:
      build: ["<agent>", "build"]
      fix: ["<agent>", "fix"]
      review: ["<agent>", "review"]
    secrets:
      CLAUDE_CODE_OAUTH_TOKEN: {secret: claude-code-oauth-token, key: CLAUDE_CODE_OAUTH_TOKEN}
  lanes:
    app: |
      version = 1
      lane = "app"
      resolver = "platform"
      runner-pool = "github-hosted"
      ci = "checks"
      slots = 1
      defaults = ["secret:CLAUDE_CODE_OAUTH_TOKEN"]
      [images]
      worker = "<your worker image>@sha256:<digest>"
      [[repositories]]
      name = "<owner>/<repository>"
      checks = ["test"]
      [[secrets]]
      name = "CLAUDE_CODE_OAUTH_TOKEN"
```

Then, from the repository root at the commit you install:

```sh
helm upgrade --install sortyard charts/sortyard -n sortyard -f sortyard-values.yaml --wait --timeout 15m
kubectl -n sortyard get pods
```

Helm returns once the migration Job has run. The engine waits for its schema Job, and the kernel
for the engine, so give the first start a few minutes. All of `sortyard-api`, `sortyard-postgres`,
`sortyard-engine` and `sortyard-kernel` are then Ready:

```sh
kubectl -n sortyard port-forward svc/sortyard-api 8080:8080 &
curl -fsS http://127.0.0.1:8080/readyz     # {"status": "ready", "database": "ok"}
```

The workflow engine has no authentication of its own. Only pods of the release namespace need
it: if your cluster enforces NetworkPolicies, admit ingress to the `sortyard-engine` pods
(port 7233) from this namespace only.

Then make the workspace, a project per lane and the first operator (README, "First operator"):

```sh
kubectl -n sortyard exec -i deployment/sortyard-api -- sortyard-api --bootstrap - < bootstrap.toml
```

## Smoke test

### 1. The cluster runs an item end to end (scripted lane)

`replica/replica.sh` installs a second release into a scratch namespace of your cluster, with
the published images, a fake GitHub and the scripted worker, then admits two items and waits
for each to be built by a worker Job, reviewed, and merged (the second across a deletion of
the kernel pod). It touches only that namespace, which it creates, and `down` deletes it.
It needs `kubectl`, `helm`, `curl` and `openssl`; no Docker.

```sh
export SORTYARD_REPLICA_CONTEXT=<your kube-context>
export SORTYARD_IMAGE=ghcr.io/sortyard/sortyard@sha256:<digest>
export SORTYARD_REPLICA_WORKER_IMAGE=ghcr.io/sortyard/sortyard-replica-worker@sha256:<digest>
./replica/replica.sh up      # namespace sortyard-smoke (SORTYARD_REPLICA_NAMESPACE)
./replica/replica.sh down
```

It ends with `lane: two items merged, the second across a kernel pod deletion`. Each item went
`admitted`, `preflight`, `building`, `checking`, `reviewing`, `merging`, `merged`: the review is
a real worker Job running the agent's `review`.

### 2. A real lane (your install)

Admit one test item in a scratch repository the lane declares, as an operator of the lane's
project. Before any build is dispatched the kernel runs one preflight probe per need of the item
(worker image, runner pool, repository, secrets, services):

```sh
# Admit one item (ITEM REPOSITORY LANE WORKSPACE PROJECT ROLE_BINDING), the way the smoke test does:
kubectl -n sortyard exec -i deployment/sortyard-api -- \
  python - smoke-1 <owner>/<scratch repository> app <workspace> <project> <operator binding> \
  < replica/admit.py

# Follow it to review and merge:
kubectl -n sortyard exec statefulset/sortyard-postgres -- psql -U sortyard sortyard -tAc \
  "SELECT state FROM sortyard.item WHERE id = 'smoke-1'"
kubectl -n sortyard get jobs -l app.kubernetes.io/managed-by=sortyard
```

The item reaches `reviewing` once a worker Job has pushed its branch, its pull request is open
and the lane's checks passed; it is `merged` when the review approved. A need that fails
preflight opens a capability-gap item naming it and the item waits.

## Upgrade and removal

Upgrade: the same `helm upgrade --install` with the new digest; the migration and engine schema
Jobs run again and are safe to rerun. Remove: `helm uninstall sortyard -n sortyard`; the
Postgres PersistentVolumeClaim is kept until you delete it.
