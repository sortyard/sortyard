# Installing Sortyard on a Kubernetes cluster

This installs the whole of Sortyard on **one** Kubernetes cluster: the API, its Postgres, the
schema migrations, the workflow engine on that Postgres, the kernel, and the worker Jobs the
kernel launches. Everything comes from this repository and public images; no cloud service,
operator, external secret store or private registry is needed.

The local replica (`./replica/replica.sh up`, [README](../README.md#run-it)) is the same chart on a
throwaway kind cluster. This page is for a cluster you keep.

## What gets installed

One Helm release in one namespace (`charts/sortyard`, every setting in its `values.yaml`):

| Part | What | Values |
|---|---|---|
| API | Deployment + ClusterIP Service on port 8080 | `api.*` |
| Postgres | StatefulSet with one PersistentVolumeClaim, and a generated password Secret | `postgres.*` (or an existing server: `postgres.enabled=false`) |
| Migrations | A Job after every install and upgrade | `migrations.*` |
| Workflow engine | Temporal server Deployment + Service, and its schema Job, on the same Postgres | `engine.*` |
| Kernel | Deployment, ServiceAccount, and a Role in the worker namespace for its Jobs (and their pods' logs, which it keeps masked) | `kernel.*` |
| Worker Jobs | Made by the kernel, one per build, fix or review, in the worker namespace | `kernel.worker.*`, `kernel.workers.*` |
| Red-main observer (optional) | Deployment | `redMain.*` |
| Traces (optional) | Sent by the kernel to an OTLP/HTTP collector you run (SigNoz) | `observability.otlpEndpoint` |

Nothing is cluster-wide but one more namespace, `sortyard-credentials`, which the chart makes for the
sign-ins and API keys, with two Roles in it. Who installs needs the right to make it, or an
administrator makes it first and `kernel.credentials.createNamespace` is set to `false`.

## Prerequisites

- **A conformant Kubernetes cluster**, 1.27 or newer: k3s, kind, kubeadm or a managed one.
  About 2 CPU and 4 GiB of memory free for Sortyard itself, plus what the worker Jobs of your
  lanes need while they run.
- **For the ready agent worker, x86-64 nodes with a recent Linux kernel.** Every command the agent
  runs is held in a sandbox that needs Landlock (Linux 6.2 or newer) and, below Linux 6.12,
  unprivileged user namespaces. Without them the agent refuses to start and says so
  ([Sandbox](../worker/README.md#sandbox-sortyard-195)).
- **A default StorageClass** (k3s ships `local-path`), or set `postgres.persistence.storageClass`.
  Or an existing Postgres 16 server: `postgres.enabled=false`, `postgres.external.host`,
  `postgres.auth.existingSecret`; its user needs `CREATEDB` for the engine's two databases
  (or create them and set `engine.database.create=false`).
- **Egress** from the cluster to `ghcr.io` and `docker.io` (images), `api.github.com` and
  `github.com` (the kernel and the workers), and whatever your agent calls (for example a
  model API). A cluster with no Internet route can mirror the images and set
  `image.repository`, `postgres.image`, `engine.image` and `engine.toolsImage`.
- **On your workstation:** `kubectl` and Helm 3.12 or newer, and a clone of this repository.
- **A GitHub App** of your own, installed on every repository a lane works in
  ([below](#the-github-app)).
- **A Claude subscription** for the agent. Claude Code builds, fixes and reviews with it. With a
  ChatGPT subscription as well, Codex can do the reviews
  ([below](#reviews-by-codex)); it is not needed.
- **A worker image** for each lane. Sortyard publishes a ready one with every commit, which this
  page uses: `ghcr.io/sortyard/sortyard:worker-<commit>`, agent command `estate-agent`
  ([worker/](../worker/README.md)). For an agent of your own, see [Worker image](worker-image.md).

## The GitHub App

Make it where the repositories are: **Settings > Developer settings > GitHub Apps > New GitHub
App** of your account, or the same page of your organisation's settings.

1. Give it any free name and any homepage URL. Under *Webhook*, clear **Active**: Sortyard asks
   GitHub and receives nothing from it.
2. Under *Repository permissions* choose **Contents: read and write**, **Pull requests: read and
   write**, **Checks: read** and **Actions: read**. Add **Workflows: read and write** only for a
   repository whose lane declares `workflow-files = true`.
3. Leave *Only on this account* chosen and press **Create GitHub App**. Note the **App ID**.
4. Under *Private keys* press **Generate a private key**. Keep the file as `github-app.pem`,
   readable by you alone.
5. Under *Install App*, install it on the account, with **Only select repositories** and the
   repositories your lanes work in.

## Images

The `publish` workflow pushes, for every commit on `main`:

- `ghcr.io/sortyard/sortyard:<commit>`: every Sortyard service, and the base of a worker image;
- `ghcr.io/sortyard/sortyard:worker-<commit>`: that image plus the ready agent (`estate-agent`,
  with Claude Code and Codex), for your lanes;
- `ghcr.io/sortyard/sortyard-replica-worker:<commit>`: that image plus the replica's scripted
  agent, for the smoke test.

Name each by digest. The digests are in the summary of the publish run of the commit you install
(Actions, `publish`), or read them yourself:

```sh
for tag in sortyard:<commit> sortyard:worker-<commit> sortyard-replica-worker:<commit>; do
  docker buildx imagetools inspect ghcr.io/sortyard/$tag | grep -m1 Digest
done
```

The first goes to `image.digest`, the second to `kernel.signIn.image` and the lane's `worker`, the
third to the smoke test.

**All must be pullable by your cluster.** They are meant to be public, and the `publish` run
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
| One per lane secret, e.g. `my-deploy-token` (none for Claude: you [sign in](#sign-in-to-claude) after the install) | e.g. `MY_DEPLOY_TOKEN` | A credential a lane declares under `[[secrets]]`, given to its agent | `kernel.worker.secrets` (by default the Secret is the lane secret's name in lower case with dashes, and the key is the name) |
| Postgres password (optional) | `password` | Only for `postgres.auth.existingSecret`; otherwise the chart generates one and keeps it across upgrades | `postgres.auth.existingSecret` |
| Engine database password (optional) | `password` | Only for an engine on its own external server | `engine.database.existingSecret` |
| Worker cluster access (optional) | `server`, `token`, `ca.crt` | Only when worker Jobs run in another cluster; the token's Role there is yours and must grant what [Kernel service](kernel.md) lists, including `get` on `configmaps`, before an upgrade | `kernel.workers.clusterSecret` |
| Image pull secret (optional) | `.dockerconfigjson` | Only for a private mirror or a private worker image | `imagePullSecrets` (Sortyard pods); the worker Jobs' service account |

```sh
kubectl create namespace sortyard
umask 077
kubectl -n sortyard create secret generic sortyard-github-app \
  --from-file=private-key.pem=./github-app.pem
```

`--from-file` keeps the value off the command line and out of your shell history.

### Model credentials

The workspace's model credentials (Claude and Codex sign-ins, Anthropic and OpenAI API keys)
are not Secrets you create. They are written through the API, which the console's Settings
screens use. They are kept in the credential store (`kernel.credentialStore`,
default `kubernetes`). Each kind (`byos/claude`, `byos/codex`, `byok/anthropic`,
`byok/openai`) holds any number of named credentials.

| Operation | Who | What |
|---|---|---|
| `GET /v1/workspaces/{ws}/credentials` | admin, operator, viewer | Each kind's file names and its credentials: name, keys, when and by whom last written, status. Never a value. |
| `PUT /v1/workspaces/{ws}/credentials/{source}/{provider}/{name}` with `{"files": {...}}` | admin | Adds a name (201) or rotates it (200). `files` carries exactly the kind's file names: `CLAUDE_CODE_OAUTH_TOKEN`, `auth.json`, `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`. |
| `DELETE` on the same path | admin; operator for `byos` only | Removes that one credential (204). An operator may remove a subscription (`byos/...`), never an API key (`byok/...`, 403). |

A value goes to the store only: no response, audit entry or log line holds it. The audit
entry names the credential, its keys and who wrote or removed it. A body over 64 KiB is refused.

The chart settings:

- `kernel.credentialStore`: empty or `kubernetes` uses the default store. Each value is a
  Secret of its own, never modified (`immutable`, labelled `sortyard.io/credential`), in the
  namespace `kernel.credentials.namespace` (default `sortyard-credentials`), which the chart
  makes when `kernel.credentials.createNamespace` is true (kept on uninstall). Which value a
  credential holds, and its revision, are the database's: every write is one compare-and-set
  that moves the credential to its new value (runner doctrine R3). The chart gives the API and
  the kernel each a Role there to create, get and delete Secrets, and nothing else; no pod
  mounts one: the kernel copies the value a Job was chosen on into the Job's own immutable
  Secret `<job>-credential`, deleted with the Job. The four Secrets `sortyard-credential-*` an
  earlier release wrote in the worker namespace are still made and only read: at an upgrade the
  kernel carries each value in them over to a value of its own, once.
- `kernel.credentialWorkspace`: the store is the installation's, so its credentials belong to one
  workspace. The API answers the credential operations only there, and any other workspace gets
  404. Empty means nothing is shared by default, and every credential operation answers 503
  (reason `credential_workspace`). Set it to the workspace `sortyard-api --bootstrap` made.
- With the workers in another cluster, or to keep credentials in a vault of your own, register
  a store under the `sortyard.credential_stores` entry point and name it in
  `kernel.credentialStore`. The chart then makes none of the Secrets above.

The subscription and sign-in operations answer in `kernel.credentialWorkspace` too, like the
credential operations. Besides `setCredential`, the API writes the store by a Codex (ChatGPT)
sign-in by device code (`startCodexSignIn`, then `pollCodexSignIn` until it is complete): it
stores the Codex CLI's `auth.json` as the named credential `byos/codex/<name>`. The API calls the issuer at
`https://auth.openai.com` (`SORTYARD_CODEX_ISSUER` overrides it), so its pod needs egress there,
and the ChatGPT account needs "Allow device code login" turned on (ChatGPT, Settings,
Security).

Claude Code signs in by authorize link and code (`startClaudeSignIn`, `pollClaudeSignIn` until it
shows `authorize_url`, `submitClaudeSignIn` with the code Claude shows and, as `account`, the e-mail address of the Claude
account, which Claude does not say itself, `pollClaudeSignIn` until complete). It needs `kernel.signIn.image`: an image that holds both `sortyard-worker` and the
claude CLI, such as a lane's worker image built on this release, by digest. The kernel starts a
short Job from it that runs `claude setup-token` and stages the token in the Secret
`sortyard-sign-in-claude-staged`; the kernel stores it to `byos/claude/<name>` (as
`CLAUDE_CODE_OAUTH_TOKEN`) as a compare-and-set on the revision the Job was given at launch, so
the token never passes through the API, and a Job whose credential was removed or written since
writes nothing. The Job needs egress to claude.ai and console.anthropic.com. The chart then
makes the channel Secret `sortyard-sign-in-claude`, the staging Secret and the Job's service
account `<release>-sign-in`, which may get and patch the channel and patch the staging Secret,
nothing else; the API gets the channel added to its Role, and no Job rights. One Claude sign-in runs at a time.

A workspace-wide admin or operator starts, polls and cancels either sign-in (Codex completes
when a poll finds the code approved at the issuer; Claude also takes `submitClaudeSignIn` with
the code Claude shows), sees the pending ones in `listSubscriptions`, and removes a subscription.
A project-confined token is refused (403) by the sign-in operations; its `listSubscriptions`
answers each subscription's state without the pending sign-ins.

The console's Settings > Subscriptions page starts and shows these sign-ins. A worker Job runs on a
stored credential when its provider's template names the credential's kind (`credentials`, as in
the values under [Install](#install)).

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
    appId: "<App ID>"
    appKeySecret: sortyard-github-app
  credentialWorkspace: ws-acme            # the workspace you make below
  signIn:
    image: ghcr.io/sortyard/sortyard@sha256:<the digest of worker-<commit>>
  worker:
    agents:
      build: ["estate-agent", "build"]
      fix: ["estate-agent", "fix"]
      review: ["estate-agent", "review"]
    providers:
      claude:                             # run on the Claude sign-in kept in Settings
        argv: ["estate-agent", "{stage}", "--model", "{model}"]
        credentials: ["byos/claude"]
  lanes:
    app: |
      version = 1
      lane = "app"
      resolver = "platform"
      runner-pool = "github-hosted"
      ci = "checks"
      slots = 1
      [images]
      worker = "ghcr.io/sortyard/sortyard@sha256:<the digest of worker-<commit>>"
      [[repositories]]
      name = "<owner>/<repository>"
      checks = ["test"]                   # the name of a job of its workflow
```

Then, from the repository root at the commit you install:

```sh
helm upgrade --install sortyard charts/sortyard -n sortyard -f sortyard-values.yaml --wait --timeout 15m
kubectl -n sortyard get pods
```

Helm returns once the migration Job has run. The engine waits for its schema Job, and the kernel
for the engine, so give the first start a few minutes. Until the migrations have run, the kernel
logs that relations do not exist; that ends by itself. All of `sortyard-api`, `sortyard-postgres`,
`sortyard-engine` and `sortyard-kernel` are then Ready:

```sh
kubectl -n sortyard port-forward svc/sortyard-api 8080:8080 &
curl -fsS http://127.0.0.1:8080/readyz     # {"status": "ready", "database": "ok"}
```

The workflow engine has no authentication of its own. Only pods of the release namespace need
it: if your cluster enforces NetworkPolicies, admit ingress to the `sortyard-engine` pods
(port 7233) from this namespace only.

Then make the workspace, a project per lane and the first operator. `bootstrap.toml` is the
example of [First operator](operators.md#first-operator), whose names this page uses:

```sh
kubectl -n sortyard exec -i deployment/sortyard-api -- sortyard-api --bootstrap - < bootstrap.toml
```

### Open the console

With the port-forward above, the console is at `http://127.0.0.1:8080/console/`. Get a token for the
operator, choose *Break-glass: sign in with an API token* there and paste it. The commands below
read it from `TOKEN`, in the same shell:

```sh
TOKEN=$(kubectl -n sortyard exec deployment/sortyard-api -- \
  sortyard-api --issue-operator-token rb-first-admin --on-behalf-of "<your name>")
echo "$TOKEN"
```

It is a break-glass credential and lasts 12 hours (`--ttl` sets another time).

Sortyard's comment on each reviewed pull request links to the item in the console, at this address
until you set another: `kernel.consoleUrl`, the origin you reach the console at.

For people to sign in as themselves, set up your identity provider
([Signing in to the console](operators.md#signing-in-to-the-console)).

### Sign in to Claude

1. In **Settings > Subscriptions** press **Sign in to Claude Code** and open the link. Approve there,
   then enter the e-mail address of that Claude account and the code that Claude shows, and submit.
   The link is good for 15 minutes.
2. In **Settings > Providers**, under **Review**, choose the provider `claude`, the model `opus` and
   the provider's default effort, and save. The default there is Codex, which needs a ChatGPT login.
   The API does the same:

```sh
curl -fsS -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"provider": "claude", "model": "opus"}' \
  http://127.0.0.1:8080/v1/workspaces/ws-acme/provider-config/review
```

### Reviews by Codex

Optional, with a ChatGPT subscription. The ready agent reads the Codex CLI's login from a Secret, not
from the sign-in in Settings: make one from the `auth.json` that `codex login` writes, add the values,
upgrade the release, and leave the provider of **Review** at `codex`:

```sh
kubectl -n sortyard create secret generic codex-auth-json --from-file=CODEX_AUTH_JSON=./auth.json
```

```yaml
kernel:
  worker:
    providers:
      codex:
        argv: ["estate-agent", "{stage}"]
        secrets: ["CODEX_AUTH_JSON"]
```

### A worker Job's log

While a build, fix or review Job runs, the kernel's log collector reads what its containers print
every 15 s and keeps it in Postgres, masked (`***` in place of credential-shaped text), up to
2 MiB per dispatch; it is read the same after the pod is gone. A log whose Job or pod was gone
before its last lines were read is marked incomplete, and `--follow` then exits 3. Read it with the API
(`getItemLog`) or the `sortyard` command line, which ships in the image and installs with the
package (`pip install` of this repository):

```sh
export SORTYARD_URL=http://127.0.0.1:8080 SORTYARD_WORKSPACE=<workspace> SORTYARD_TOKEN=<token>
sortyard logs <item>             # the item's latest dispatch, as kept so far
sortyard logs <item> --follow    # and on, live, until its Job has ended
sortyard logs <item> --dispatch 3
```

An item that stopped (getItem's `stop`) links to the log of the dispatch it stopped from
(`stop.log`).

### Traces

The kernel sends one trace per item to an OTLP/HTTP collector, SigNoz's ingest for example, when
`observability.otlpEndpoint` names it (the kernel's `OTEL_EXPORTER_OTLP_ENDPOINT`; spans go to
`<endpoint>/v1/traces` in OTLP's JSON encoding). Empty, the default, tracing is off:

```sh
helm upgrade sortyard charts/sortyard -n sortyard --reuse-values \
  --set observability.otlpEndpoint=https://signoz.example.com
```

An item's trace is sent once the item has ended (merged or withdrawn), from what the kernel
recorded as it worked, so every span says whether the item merged; a running item has no trace
in SigNoz yet. Items that ended more than a day before tracing was turned on are not sent. The
trace's root span is the item's workflow; under it, one span per stay (preflight, the build, CI,
the review, the merge, any fix or decision); under a build, fix or review, a span per worker Job
attempt (a credential failover is an attempt of its own), with the workflow and table version,
the item's kind and risk tier, the provider, model, effort and time limits the Job ran with, the
agent's measured duration and given seconds, what the agent reported of its run (turns, tool
calls, compactions, tokens, when its command writes them; see
[What an agent command may rely on](worker-image.md#what-an-agent-command-may-rely-on)
for the stats file) and how it ended (built, fixed, stuck, approved, findings, `timed-out`, failed, withdrawn, interrupted). Attributes hold names, numbers and flags only:
never log text, prompts, findings or credentials. getItem's `trace_id` is the item's trace id
(the same whether or not tracing is on); getItemLog serves it with each dispatch's log, and each
worker Job prints it as the first line of its log. A collector that is down or refuses costs
only spans: they are sent from a bounded queue in the background, and the kernel logs the
failure and goes on. The kernel also reads `OTEL_EXPORTER_OTLP_HEADERS` (`key=value,key=value`)
for a collector that needs an ingestion key; the chart does not set it.

## Smoke test

### 1. The cluster runs an item end to end (scripted lane)

`replica/replica.sh` installs a second release into a scratch namespace of your cluster, with
the published images, a fake GitHub and the scripted worker, then admits two items and waits
for each to be built by a worker Job, reviewed, and merged (the second across a deletion of
the kernel pod). It touches only that namespace and its credential store's namespace
(`<namespace>-credentials`, never your install's `sortyard-credentials`), which it creates, and
`down` deletes both.
It needs `kubectl`, `helm`, `curl` and `openssl`; no Docker.

```sh
export SORTYARD_REPLICA_CONTEXT=<your kube-context>
export SORTYARD_IMAGE=ghcr.io/sortyard/sortyard@sha256:<digest>
export SORTYARD_REPLICA_WORKER_IMAGE=ghcr.io/sortyard/sortyard-replica-worker@sha256:<digest>
./replica/replica.sh up      # namespace sortyard-smoke (SORTYARD_REPLICA_NAMESPACE)
./replica/replica.sh down
```

Before the items it smoke-tests the install: `/healthz`, `/readyz` and `/v1/info` through the
API Service, the migrations recorded, the engine answering the API pod, the kernel rolled out
with its replica available, and an operator made by `sortyard-api --bootstrap` reading through
the API. Each merged item is read back through the API too. It ends with `lane: two items merged, the second across a kernel pod deletion`. Each item went
`planning`, `admitted`, `building`, `checking`, `reviewing`, `merging`, `merged`: the review is
a real worker Job running the agent's `review`.

### 2. A real lane (your install)

Ask for one small change in a scratch repository. For this one it is the repository your lane names,
with a branch `main` that holds a `hello.py` and a `test_hello.py`, and a workflow that runs on
`pull_request` and has a job `test` that runs the tests: the name under `checks` is the name of that
job. Pull requests can be squash-merged there, and `main` asks for no approval by a person and no
merge queue (with a queue the App also needs *Merge queues: read and write*). Then:

```sh
curl -fsS -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  http://127.0.0.1:8080/v1/workspaces/ws-acme/items -d @- <<'EOF'
{"id": "first-1", "project_id": "proj-app", "lane": "app", "risk_tier": "low",
 "repository": "<owner>/<scratch repository>",
 "title": "Greet the world when no name is given",
 "spec": {"runner": "platform",
          "outcome": "greet() in hello.py, called without a name, returns Hello, world!",
          "acceptance": [{"test": "test_hello.py", "name": "greets the world when no name is given"}]}}
EOF
```

Say in `outcome` what is true afterwards, and in `acceptance` which test shows it. Follow the item
in the console, or here:

```sh
kubectl -n sortyard exec statefulset/sortyard-postgres -- psql -U sortyard sortyard -tAc \
  "SELECT state FROM sortyard.item WHERE id = 'first-1'"
kubectl -n sortyard get jobs -l app.kubernetes.io/managed-by=sortyard
```

The item starts in `planning`, where the kernel runs one preflight probe per need of the item (worker
image, runner pool, repository, secrets, services); a need that fails opens a capability gap that
names it, and the item waits. It reaches `reviewing` once a worker Job has pushed its branch, its pull
request is open and the lane's checks passed. When the review approves it goes to `merging`, and to
`merged` once GitHub says so. A change this small takes a few minutes.

## Upgrade and removal

Upgrade: the same `helm upgrade --install` with the new digest; the migration and engine schema
Jobs run again and are safe to rerun.

**Upgrading to the one-pass default (SY-DEC-043).** From the release that makes the one-pass
workflow the shipped state table, an item admitted in a workspace or project that adopted no
table of its own runs it: a build must end with local proof (tests run and the changed system
started, recorded on the item) and a fix answers every finding. Before admitting new work on
that release, either give every lane a worker image built on a release that carries the
one-pass contract (its agent is asked for the proof and the answers, and a build without proof
is `unproven`, a decision), or adopt the earlier table at the workspace through the definition
registry (`POST .../definitions/state-table/versions`) to keep the verify-round flow.
`definitions.adoptLevel` governs only which rules level an adoption may store; it does not pick
the default. Left empty it adopts levels up to 9: rules level 10 (a decision state's `auto-direct`,
sy-fix-diff-hold-auto-direct) is adopted only when the setting names 10, once every kernel and
worker image that may run its items reads it. **The evidence is CI (owner intent I123).** From the release that carries it the worker runs no
proof of its own (T1's `proof` container and its `unproven` outcome are gone): a build or fix
runs the project's tests as its own practice, sees that a user-flow test in the repository's CI
proves the item's outcome (the flow's existing test, changed by a case at most; a new file only
for a new flow), and pushes; the pull request's CI is the evidence. A lane
file that still declares `proof = {...}` on a `[[repositories]]` entry keeps loading (the key
is read and ignored): drop it after the install. Rebuild every lane's worker image on that
release (the Job is clone, agent and push again). A Job still running an image from before
that reports `unproven` is read as what T1 turned into it (built, or fixed or replied), so the
item goes on to CI. Items already admitted keep the table they were pinned to; after a rollback to a
release before the one-pass contract (sortyard 00a0eb5 and earlier read it; 1a1ce46 and
earlier do not), an item pinned to the one-pass table whose stay reports `unproven`,
`replied` or `unresolved` waits out its limit and goes to a decision. Remove: `helm uninstall sortyard -n sortyard`; the
Postgres PersistentVolumeClaim is kept until you delete it.
