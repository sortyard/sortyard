# Sortyard

> **Documentation:** start at [`docs/system/`](docs/system/README.md): what Sortyard is,
> concepts, an item's life end to end, one page per platform component, the runner doctrine,
> operations, the roadmap, where things stand live, and a decisions index.

> **Governing scope: [SY-DEC-005](DECISIONS.md#sy-dec-005) (2026-11-23 amendment).** Sortyard is
> the workflow kernel plus the tracker view of company/HARNESS-V3.md, stored to Postgres only
> (SY-DEC-004 no longer applies to the core), with a durable workflow engine behind one module.
> Delivery-plan increments MS1, MS2 and MS6 are deferred until the kernel runs one lane.

Sortyard is an open-source delivery harness — conductor, control plane and task manager —
deployed with one Helm chart, with a UI for everything for the operator and APIs for everything
for agents. The design record is [`DESIGN.md`](DESIGN.md) (architecture: §4); the stack is
decided in [`DECISIONS.md`](DECISIONS.md) (SY-DEC-001); the frozen domain model and API
contract are in [`spec/`](spec/).

This repository is at **Phase 1**: the §4 services exist as entry points, the API service
serves the Phase 1 REST surface of the OpenAPI spec behind service-account tokens and the §7
permission matrix (below), the chart installs the API plus Postgres with the §3 domain schema
and the event ledger migrated in, and the kernel service (below) takes items from admitted to
merged on the workflow engine.

**The exit test of HARNESS-V3 phase 1 ("Kernel to merge") was met on 2026-11-25:** one
Walwarden item went from admitted to merged with no hand action, and then 10 more in a row did the
same, on the estate kernel. This is the exit test only; phase 1's other deliverables are not re-checked
here. The evidence is in
[`docs/evidence/phase-1-exit.md`](docs/evidence/phase-1-exit.md) (SORTYARD-180).

Contributors and agents: start with [`AGENTS.md`](AGENTS.md), the repo brief (architecture
map, build loop, conventions, known gaps).

The [ecosystem requirements baseline](docs/requirements/README.md) is kept as reference: it
holds requirement IDs, acceptance and provenance, not the build order, which SY-DEC-005 sets.
Its contracts describe planned capabilities; the code and runbooks below describe the
existing Postgres implementation.

**Installing on a cluster you keep** (k3s or any conformant Kubernetes): [`docs/install.md`](docs/install.md)
— prerequisites, the Secrets to create, one `helm install`, and a smoke test that runs an item
through review to merge on your cluster.

## Quickstart — a running, empty Sortyard on a local cluster

**One command:** `./replica/replica.sh up` checks the tools listed below (and their
versions), then does all of the following on a kind cluster. It also adds the workflow engine
and the kernel, with a fake GitHub as the one outside provider, smoke-tests the result and runs
two items to merged.
`./replica/replica.sh down` removes it. Details are in [`AGENTS.md`](AGENTS.md#local-replica).
The manual steps:

You need [Docker](https://docs.docker.com/get-docker/),
[kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation),
[kubectl](https://kubernetes.io/docs/tasks/tools/) and
[Helm 3](https://helm.sh/docs/intro/install/) (tested with kind v0.25.0, kubectl v1.31.4 and
Helm v3.16.3; the replica also needs curl). Run every command from the repository root.

```sh
# 1. A throwaway Kubernetes cluster.
kind create cluster --name sortyard

# 2. Build the image and hand it to the cluster (no registry needed). The tag must match
#    appVersion in charts/sortyard/Chart.yaml, which is what the chart deploys by default.
docker build -t ghcr.io/sortyard/sortyard:0.1.0 .
kind load docker-image ghcr.io/sortyard/sortyard:0.1.0 --name sortyard

# 3. Install: the API service + Postgres, configured by charts/sortyard/values.yaml. Helm
#    returns once the migration Job has created the schema in the empty database
#    (its log: kubectl logs job/sortyard-migrate).
helm install sortyard charts/sortyard
kubectl rollout status statefulset/sortyard-postgres --timeout=180s
kubectl rollout status deployment/sortyard-api --timeout=180s

# 4. Talk to it.
kubectl port-forward svc/sortyard-api 8080:8080 &
curl http://localhost:8080/readyz    # {"status": "ready", "database": "ok"}
curl http://localhost:8080/v1/info   # {"name": "sortyard", "version": "0.1.0", "services": [...]}
```

`/readyz` is ready only once the API reaches Postgres; `/healthz` is liveness. To remove
everything: `kind delete cluster --name sortyard`.

Every setting lives in the one values file, `charts/sortyard/values.yaml`. To use an existing
Postgres instead of the bundled one:
`helm install sortyard charts/sortyard --set postgres.enabled=false --set postgres.external.host=<host> --set postgres.auth.existingSecret=<secret with key "password">`.

### Develop locally (Python 3.11+)

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
ruff check . && ruff format --check .   # lint
mypy                                     # strict typecheck
pytest                                   # tests/ (chart tests need helm on PATH)
pytest spec                              # the Phase 0 schema + OpenAPI tests
python -m sortyard.models.codegen --check   # generated models match spec/ (CI fails on drift)
sortyard-api                             # serves on :8080; SORTYARD_DATABASE_HOST/PORT locate Postgres
```

The migration, ledger and API tests (`tests/test_migrations.py`, `tests/test_api_*.py`) run
against a real Postgres and are skipped without one. Point them at any server you may create
databases on, using the standard libpq variables (each run creates and drops its own database):

```sh
docker run -d --name sortyard-pg -e POSTGRES_PASSWORD=pw -p 5432:5432 postgres:16-alpine
PGHOST=localhost PGUSER=postgres PGPASSWORD=pw pytest tests/test_migrations.py   # needs psql
```

The console (`/console/`) is a build output, not in git (SY-DEC-030). Build it from `console/`
(Node 24, the version the image uses) before serving or testing it:

```sh
cd console && npm ci && npm run typecheck && npx vitest run && npm run build   # writes src/sortyard/console/static
```

Without the build, `sortyard-api` serves everything else and answers `/console/` with 503
`console_not_built`, and the bundle checks (`tests/test_console_bundle.py`) skip, naming the
build; CI sets `SORTYARD_REQUIRE_CONSOLE=1`, so there they fail instead. The image builds the
bundle itself (the Dockerfile's `console` stage), so an installed image always has it.

## API service (Phase 1)

`sortyard-api` is the only door (design §4). Under `/v1/workspaces/{workspace_id}/` it serves
the Phase 1 surface of [`spec/openapi.json`](spec/openapi.json): tasks (create, groom, ready,
claim, advance, hand back, block/unblock, cancel, requeue, per-task DecisionLog), lanes,
policy read paths (policies, prioritization and sequencing policies, with their versions) and
policy edits, the DecisionLog, decisions, a build worker's context-packet read and result
submit, findings, the Integrator instruction, role bindings and service-account tokens. It also
runs a prompt as an ad-hoc job (`createAdhocJob`, `POST .../adhoc-jobs {"project_id": ...,
"lane": ..., "prompt": ...}`, admin and operator): the prompt is admitted as a non-code item,
with no item spec to write, on a project whose state table has the non-code stage; its
reviewed report is read with `getItem` (`spec.deliverable.text`), and no pull request is made.
After a 503 the same request posted again finishes the job that may have started, or is refused
(409) if the installation now starts workflows with other markers; it never starts a second.
What each project used in a period is read with `getUsage` (`GET .../usage?from=&to=&project_id=`;
admin, operator and viewer): per project and stage, the Jobs, time, turns and tokens of the stays
that ended in it, and how many of those stays had no stats. The
routed operations and the roles allowed on each are `sortyard.api.permissions.OPERATIONS`,
held to the spec's `x-sortyard-roles` by `tests/test_api_contract.py`, which also runs every
operation against the spec's status codes and response schemas.

Every call carries `Authorization: Bearer <token>`. Tokens are stored only as SHA-256 hashes
(`sortyard.api_token`, migration 0002) and are confined to one workspace:

- **Service accounts** (§7): an admin issues a token for an `agent-service-account`
  RoleBinding with `POST .../role-bindings/{id}/tokens {"agent_role": ...}`. A `build-worker`
  token names its `stage_run_id` and reaches only that stage run's context packet and result
  (once); a `sensor` token names its `project_id` and files findings and `origin: sensor`
  tasks there only; a `grooming-agent` token creates and grooms (`origin: grooming`), never
  claims or merges; only the `conductor` claims, advances, hands back or instructs the
  Integrator; only operator accounts edit policies and lanes or answer decisions. A token is
  refused (422 `create_and_claim`) if it — together with the service account's other live
  tokens — would both create and claim tasks; the table refuses such a row too.
- **Operators** (bootstrap and break-glass): until OIDC sessions land, an operator credential is
  printed by `sortyard-api --issue-operator-token <role-binding-id> --on-behalf-of <human>`
  (admin/operator/viewer/filer bindings; the binding's current role applies on every call), e.g.
  `kubectl exec deployment/sortyard-api -- sortyard-api --issue-operator-token rb-admin
  --on-behalf-of jo`. An operator token is a break-glass credential, so `--on-behalf-of`, naming
  the accountable human the token is issued for, is **required** (SY-DEC-028 (4).3): one without
  it is refused at issue. The token is flagged `break_glass`, so every AuditLog entry and ledger
  Event of an action it takes carries both it and that human as `on_behalf_of`
  (`sortyard auth whoami` prints the identity a caller authenticated as). A service account gets
  its token from `issueServiceAccountToken` instead and takes no `--on-behalf-of`. The binding
  comes from `sortyard-api --bootstrap` ([First operator](#first-operator)).
  A `filer` binding is for an agent that files ad-hoc work: its token creates backlog entries
  and reads backlog entries, items and timelines (in its project, if the binding is
  project-scoped), nothing else. It renews itself with `POST /v1/session/renew` (`renewSession`):
  a fresh token of the same binding; the presented one is not revoked and stays valid until its own expiry (SY-DEC-035), because copies of one token are shared through the credential store.
- **Acting identities** (an agent acting for a person): made, given a token and revoked from the
  API pod, each run printing one line:

  ```sh
  # Prints the new identity's id. Its rights are a subset of the principal's; wider is refused.
  sortyard-api --create-identity build-agent --principal <principal-id> --kind agent \
    --rights view,stage.start,credential.personal.write
  sortyard-api --issue-identity-token <identity-id> --ttl 3600
  sortyard-api --revoke-identity <identity-id>   # its tokens are refused from the next request
  ```

  An identity acts over the API with the highest role all of whose rights it holds: `view` alone
  reads; the three rights above also admit items; `stage.start` alone reaches nothing. The
  principal must be a member of exactly one workspace. The AuditLog entry of a create or a revoke
  names the command as actor (`system/sortyard-api-create-identity`,
  `system/sortyard-api-revoke-identity`) and the principal as `on_behalf_of`, and is flagged
  `break_glass`.

Every mutation writes an AuditLog entry and a ledger event.

### First operator

A new deployment has no workspace, no project and no operator, and the API takes no call
without an operator's token. `sortyard-api --bootstrap FILE` makes them from a declaration
file, and `--issue-operator-token` then prints a token for a binding the file declares. Both
are interim, until OIDC sessions exist.

The declaration is TOML: one workspace, with its projects, operators and role bindings. Each
entry is the object as its schema in [`spec/`](spec/) defines it (`workspace`, `project`,
`operator`, `role-binding`), without `workspace_id`. It holds no credential.

```toml
[workspace]
id = "ws-acme"
name = "Acme"
# installation_id: leave it out for the deployment's own installation: its id is the API
# service's SORTYARD_INSTALLATION_ID (default inst-sortyard), and it is created as a provisional
# record if there is none.

[[projects]]
id = "proj-app"
name = "App"
archetype = { id = "arch-saas-product", version = "1.0.0" }
repos = []
tracker = { kind = "internal" }
state = "active"

[[operators]]
id = "op-first"
subject = "oidc|first"        # the OIDC subject this operator will sign in as
display_name = "First operator"
state = "active"

[[role_bindings]]
id = "rb-first-admin"
principal = { kind = "operator", id = "op-first" }
role = "admin"                # admin, operator, viewer or filer
scope = { kind = "workspace" } # or { kind = "project", ref = "proj-app" }
```

```sh
# 1. Create what the file declares (FILE, or - for standard input; a Job can mount the file).
kubectl exec -i deployment/sortyard-api -- sortyard-api --bootstrap - < bootstrap.toml
# 2. A token for a declared binding. An operator token is a break-glass credential, so
#    --on-behalf-of (the accountable human it is issued for) is required (SY-DEC-028 (4).3).
kubectl exec deployment/sortyard-api -- \
  sortyard-api --issue-operator-token rb-first-admin --on-behalf-of "First operator"
```

What the command does:

- It validates every entry as the API validates a request body (the generated model and the
  full JSON Schema), and checks that a binding's operator and a project scope's project are
  declared or already in the workspace.
- It creates what is missing, in one transaction, and prints one line for each object:
  `created <kind> <id>` or `unchanged <kind> <id>`. A created role binding's line also says
  what it grants: `created role_binding rb-first-admin (admin for operator op-first, scope
  workspace)`. It prints no credential and issues none.
- Running it again with the same file changes nothing. Add a project or an operator to the
  file and run it again: only the new objects are created.
- An object that exists with different content is **refused and named, never overwritten**
  (so is an invalid entry). A refused run writes nothing at all and exits 1. To change an
  existing object, use the API. A workspace made by the former shadow conductor (removed,
  SY-DEC-027) has its id as its name: declare that name. A file that leaves `installation_id` out is the same
  declaration only under the same `SORTYARD_INSTALLATION_ID`: run under another value, it
  differs from the stored workspace and is refused.
- The file declares operators and their bindings (`admin`, `operator`, `viewer`, `filer`). An
  `agent-service-account` binding is refused here: an admin grants those through the API.
- `--bootstrap` and `--issue-operator-token` are separate runs; giving both, or an empty
  value, is a usage error (exit 2).
- Each object it creates is in the AuditLog (channel `system`) and the ledger, with the actor
  `system/bootstrap`.

[`replica/bootstrap.toml`](replica/bootstrap.toml) is the file the local replica uses.

### Signing in to the console

People sign in through the installation's identity provider (`src/sortyard/api/signin.py`,
SY-DEC-028 (1)): the console's "Sign in with <provider>" posts to `/v1/auth/start`, the API
runs the authorization-code flow with PKCE through the configured auth adapter, requires a
second factor asserted for that sign-in, and keeps the session as an HttpOnly, SameSite=Strict
cookie. The person must be a member of the workspace (`sortyard.principals`); an owner or admin
acts as `admin`, `role=member` as `operator`, a viewer as `viewer`. Pasting an operator token
stays, behind the console's break-glass link, for machines and break-glass.

Turn it on with the chart's `kernel.auth` values (the API's `SORTYARD_AUTH_*` settings):

```yaml
kernel:
  auth:
    publicUrl: https://sortyard.example.com   # the redirect URI is this + /v1/auth/callback
    workspace: ws-acme
    oidc:
      issuer: https://accounts.google.com
      existingSecret: sortyard-auth-oidc      # keys client-id and client-secret
      evidence: '{"rule": "amr_mfa", "provider": "google", "source": "https://developers.google.com/identity/siwg/security-bundle"}'
      claims: '{"id_token": {"amr": {"essential": true}}}'
```

There is no default evidence rule, and none that accepts a sign-in without a second factor
unless the deployer says so. Google sends `amr` only when "Authentication strength claims" is
enabled for the client (Google Auth Platform, Settings, Advanced; the app must be in production
and verified) and requested (`claims` above); `amr` must contain `mfa`. Until the app is
verified, the rule may carry an explicit waiver with its reason, `"accept_without_second_factor":
"<reason>"`: a sign-in whose token evidences no second factor is then accepted and its session
recorded as having none (`principal_session.second_factor_asserted` false,
`second_factor_waiver` the reason). Invites still need a second factor. Remove the key to
restore strict mode; sessions begun under the waiver can then be found by that column and
revoked. While the Secret is missing the API runs with
browser sign-in off; a configuration that is present but wrong stops the API.

The first owner of a workspace (it has none yet) is declared by the operator and claims it by
signing in:

```sh
kubectl exec deployment/sortyard-api -- sortyard-api --declare-owner ws-acme \
  --issuer https://accounts.google.com --email owner@example.com   # or --subject
```

The declaration lives 24 hours by default (`--claim-ttl`, at most 7 days). The owner just
presses "Sign in with ..." on the console: a sign-in from that issuer carrying that email as
verified (or being that subject) claims the workspace, while it still has no owner. Anyone
else who signs in meanwhile gets nothing and is told the workspace is waiting for its owner
(not which account). The command also prints a single-use claim code. It is optional: "I have
an owner claim code" on the sign-in screen presents it with the same match, and five
presentations by another account spend it. Further people join by invite.

### Backlog

Work is written down, ranked and admitted in Sortyard itself (SY-DEC-021), through
`/v1/workspaces/{workspace_id}/backlog`. `sortyard-backlog` is its command line, a client of
the API only. It reads `SORTYARD_URL` (the API base), `SORTYARD_WORKSPACE` and
`SORTYARD_TOKEN`, and never prints the token. It exits 0 when done, 1 when the API refused
and 2 for a usage error; `--json` (before the command) prints the API's answers as JSON.

An entry file is YAML or TOML (`.toml`):

```yaml
id: app-login-rate-limit           # the id the item is admitted under
project: proj-app
title: Rate-limit the login form
spec:
  runner: platform                 # who takes it: platform, local-agent, or ask
  outcome: A sixth failed login in a minute is refused with 429.
  acceptance:
    - {test: tests/test_login.py, name: test_rate_limit}
lane: example                      # optional, like repository, base, risk_tier,
repository: acme/app               # blocked_by and source
```

```sh
export SORTYARD_URL=http://127.0.0.1:8080 SORTYARD_WORKSPACE=ws-acme SORTYARD_TOKEN=...
sortyard-backlog add entries/*.yaml     # per file: created, same, or the refusal
sortyard-backlog list --project proj-app        # rank, id, state, lane, title [item state]
sortyard-backlog rank app-login-rate-limit --top  # or --before X, --after X, --bottom
sortyard-backlog admit app-login-rate-limit --need secret:APP_DEPLOY_TOKEN
sortyard-backlog show app-login-rate-limit      # the entry as YAML, with `admittable`
sortyard-backlog unpickable --project proj-app  # entries with no spec.runner (a report)
sortyard-backlog drop app-old-idea --reason "superseded by app-login-rate-limit"
```

The backlog refuses (422, naming `spec.runner`) an entry whose lane runs no runner matching its
`spec.runner`, a missing one included, or whose lane has no capability file here; a lane's
runners are its capability file's `runners` (platform and local-agent when left out; `ask`
only when listed). The one exception is a parked entry: `spec.parked` true or a reason (or the
findings filer's `held`) is accepted without a runner, is never admitted by the feeder, and
reads as not admittable until it is unparked. A read of one entry says whether it is
`admittable` and, when not, why (`admittable_reasons`: runner, blocked_by, refusal, ...).

`admit` prints the item, or the admission's reasons; its `--lane`, `--repository`, `--base`
and `--risk-tier` override the entry's for this admission.

## Kernel service

`sortyard-kernel` takes an item from admitted to merged: it is the workflow engine's worker,
with every owner of the item state table, and the observer loop that asks GitHub and the
cluster how each item's outside work is going. The chart installs it with `kernel.enabled=true`
(which needs `engine.enabled=true`, the workflow engine server on Postgres): one Deployment, a
service account, and a Role in the worker namespace that grants what the worker Jobs' port
calls and nothing else. The API then mounts the lane files too and admits items
(`POST /v1/workspaces/{id}/items`).

When a project state table makes `merging` person-owned, the observer waits for GitHub to
confirm that someone merged the pull request. It acknowledges only the recorded green check's
pull request and head, with the admitted repository and base and the item's worker branch still
matching. This look requests pull-request read access and records the merge commit on the item's
terminal run.

What it runs on is values, mounted as files (`charts/sortyard/values.yaml`, `kernel.*`): the
lane capability files (`kernel.lanes`, format `src/sortyard/kernel/lane_example.toml`), the
decision policy (`kernel.decisionPolicy`) and how workers run (`kernel.worker`: the agent
command for build, fix and review). Every credential is a Secret you create and name; the
render fails when one is missing, and none is optional:

```sh
# The GitHub App the lanes' tokens are minted from: its id in the values, its key in a Secret.
kubectl create secret generic github-app --from-file=private-key.pem=<the App's private key file>
helm upgrade sortyard charts/sortyard --reuse-values \
  --set engine.enabled=true --set kernel.enabled=true \
  --set kernel.github.appId=<App id> --set kernel.github.appKeySecret=github-app \
  --set-file kernel.lanes.<lane>=<lane capability file> \
  --set-json 'kernel.worker.agents={"build":["<agent>","..."],"fix":["<agent>","..."],"review":["<agent>","..."]}'
kubectl logs -f deployment/sortyard-kernel
```

A repository can be served by an App of its own (SY-DEC-022): `kernel.github.apps` lists more
Apps, each with its id, key Secret (`appKeySecret`, `appKeySecretKey`, default
`private-key.pem`) and the repositories it serves (`owner/name` or `owner/*`; an exact name
beats `owner/*`). Every GitHub call for a repository it names, from the kernel and from the
red-main observer, is made as that App; every other repository keeps the App above. The render
and the services' start refuse a repository two Apps name and an App without its key.

```yaml
kernel:
  github:
    apps:
      - name: sortyard
        appId: "6000359"
        appKeySecret: sortyard-kernel-app
        repositories: ["sortyard/sortyard"]
```

Worker Jobs run in the release's cluster by default (`kernel.workers.namespace`, default the
release namespace). To run them in another cluster, set `kernel.workers.sameCluster=false` and
`kernel.workers.clusterSecret` to a Secret with the keys `server`, `token` and `ca.crt`: no
Role is rendered and the pod holds no token of its own cluster. One replica runs; a pod that
is deleted loses nothing, since the engine and Postgres hold every item's state.

In that other cluster the token's Role is yours to keep, and a Helm upgrade does not change
it. It must grant, in the worker namespace, exactly what the chart's own worker Role grants
(`tests/test_chart.py` holds this list to it):

<!-- remote-worker-role -->
```yaml
rules:
  - apiGroups: ["batch"]
    resources: ["jobs"]
    verbs: ["create", "get", "list", "patch", "delete"]
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["list", "patch"]
  - apiGroups: [""]
    resources: ["pods/log"]
    verbs: ["get"]
  - apiGroups: [""]
    resources: ["configmaps"]
    verbs: ["create", "get", "delete"]
  - apiGroups: [""]
    resources: ["secrets"]
    verbs: ["create", "get", "patch", "delete"]
  - apiGroups: [""]
    resources: ["persistentvolumeclaims"]
    verbs: ["create", "get", "list", "delete"]
```

Before upgrading to a release that reads a Job's rounds back from its brief, add `get` on
`configmaps` to that Role (earlier releases needed only `create` and `delete`). At a failover
the kernel reads the Job's brief ConfigMap when the Job has no `<job>-history` Secret, as every
Job made before rounds were kept has none. Without `get` that read is refused (403) and no
replacement is launched for the item until the Role grants it.

A command item may keep files across its restarts (`keep: true` in its spec): name a storage
class of the worker cluster in `kernel.workers.keep.storageClass` and the size of each item's
volume in `kernel.workers.keep.size`. The class must delete a volume with its claim (reclaim policy
`Delete`, and a provisioner of its own). With no storage class, or one that does not, admission
refuses `keep`; while the kernel service that runs is older than the API, it answers 503. The lane's
worker image must be of this release or later: an older one runs no command that keeps files, and
the item says so. In another
cluster, first add the rule on `persistentvolumeclaims` above to the Role, and bind the token's
account to a ClusterRole that lets it read that one class:

<!-- remote-worker-cluster-role -->
```yaml
rules:
  - apiGroups: ["storage.k8s.io"]
    resources: ["storageclasses"]
    resourceNames: ["<kernel.workers.keep.storageClass>"]
    verbs: ["get"]
```

### Red-main observer

`sortyard-red-main` answers a red default branch of a lane repository with one triage item
(SY-V3-RED-MAIN-OWNED, DECISIONS.md SY-DEC-014). For each lane listed in `redMain.lanes` it
reads every repository the lane declares, as the GitHub App (actions and contents, read), and
looks at the newest finished run on the default branch, from a push, a schedule or a run by
hand, of each workflow whose file is on that branch. A red run newer than the lane's `since`,
with no open triage item for that repository and workflow, is admitted as an item on the lane
through the API; a later red run is recorded on that item as evidence; a green run before the
item merges withdraws it as moot. The item is then built, reviewed and merged like any other.

It acts as an operator of the lane's project: give it an operator and a role binding scoped to
that project (in the bootstrap file), and name the binding in the values. It issues itself
short-lived break-glass tokens for that binding from the database, each naming the accountable
human `onBehalfOf` gives (SY-DEC-028 (4).3).

```sh
helm upgrade sortyard charts/sortyard --reuse-values --set redMain.enabled=true \
  --set redMain.workspace=<workspace> \
  --set-json 'redMain.lanes=[{"lane":"<lane>","project":"<project>","roleBinding":"<binding>","onBehalfOf":"<human>","since":"<RFC 3339 time>"}]'
kubectl logs -f deployment/sortyard-red-main
```

### Feeder

`sortyard-feeder` keeps a lane busy without anyone there (owner intent I127). For each lane
listed in `feeder.lanes` it counts the lane's items that have not ended and, while that is under
the lane's `slots`, admits the project's next ready open backlog entry whose spec says `runner: platform` through the API
(`admitBacklogEntry`): rank order, every entry it waits on merged first. A refused admission is
kept in `sortyard.backlog_admit_refusal` with the API's reasons, and the entry is tried again
only once it changes (or after six hours). An entry a filer created (a principal whose
binding has the role filer) is not taken unless the lane says `takeFiled: true`: a filer may
file work but not start it. A lane not listed is never fed.

It acts as an operator of the lane's project, as the red-main observer does: a role binding
scoped to that project, and `onBehalfOf`, the accountable human its tokens name.

```sh
helm upgrade sortyard charts/sortyard --reuse-values --set feeder.enabled=true \
  --set feeder.workspace=<workspace> \
  --set-json 'feeder.lanes=[{"lane":"<lane>","project":"<project>","roleBinding":"<binding>","onBehalfOf":"<human>"}]'
kubectl logs -f deployment/sortyard-feeder
```

### Worker image

A worker Job runs three containers of the lane's worker image (`sortyard-worker clone`,
`agent`, `push`), so that image needs `sortyard-worker`, `git` and the agent command. The
Sortyard image has the first two and no agent. A worker image is the Sortyard image plus your
agent, in one layer:

```dockerfile
FROM ghcr.io/sortyard/sortyard:<version>
USER root
RUN <install your agent CLI>
USER 10001
```

Push it, name it by digest in the lane capability file (`[images] worker` and `ci`: they are
the same image), and give the agent's command line in `kernel.worker.agents`. The agent is run
in the item's clone with the brief on standard input, and never holds the GitHub token.
`replica/worker/` is a complete example with a scripted agent.

Sortyard publishes a ready agent worker too: [`worker/`](worker/README.md) (Claude Code builds
and fixes, Codex reviews, every command the agent starts runs in a sandbox it cannot leave, and
a Postgres 16 helper reproduces CI), as `ghcr.io/sortyard/sortyard:worker-<full commit sha>`.
Its agent commands are `estate-agent build`, `estate-agent fix` and `estate-agent review`.

To let the dashboard's provider configuration (`getProviderConfig`, Settings › Providers) pick
the agent, give a command template per provider in `kernel.worker.providers`:

```yaml
kernel:
  worker:
    providers:
      claude:
        argv: ["my-claude-agent", "--model", "{model}", "--effort", "{effort}"]
        effortFlag: "--effort"
        secrets: [CLAUDE_CODE_OAUTH_TOKEN]
      codex:
        argv: ["codex", "exec", "-m", "{model}", "-c", "model_reasoning_effort={effort}"]
        secrets: [OPENAI_API_KEY]
```

`{effort}` as a whole element (the claude example) is dropped together with its `effortFlag`
when the stage has no effort, so the command reads `my-claude-agent --model opus`. Embedded in a
longer element (the codex example, since `codex exec -c` takes `key=value`), it is replaced by
the empty string when there is none. Give every stage that runs on such a template an effort
(the review stage's default is `high`), or put the command in a wrapper script that leaves the
setting out when it is empty.

A build, fix or review Job runs its stage's provider template, with `{model}` and `{effort}`
replaced by the stored choice, or the stage's default when nothing is stored. An element that
is exactly `{effort}` is dropped when no effort is set, and so is the `effortFlag` just before
it. `secrets` are more lane-style secret names given to the agent. A stage whose provider has
no template runs `kernel.worker.agents` as before. With neither, the dispatch ends at once and
gives the reason. `getProviderConfig` reports `applied: true` for the stages a template covers.
The Job's stay records the provider and model, and a retried dispatch reuses the argv and
secrets its Job was made with.

A template can run on the credentials entered in Settings, not a fixed lane secret, by naming
their kinds in order of preference (DECISIONS.md SY-DEC-031):

```yaml
      claude:
        argv: ["my-claude-agent", "--model", "{model}"]
        credentials: ["byos/claude", "byok/anthropic"]
      codex:
        argv: ["codex", "exec", "-m", "{model}"]
        credentials: ["byos/codex", "byok/openai"]
        credentialPaths: {"byos/codex": "/home/worker/.codex/auth.json"}
```

The Job gets the first usable credential by reference to its Secret, never as a copy. An API
key becomes the environment variable of its name. A login file is mounted read-only at its
`credentialPaths` entry; the kernel does not start when a template names a file kind without
one. While a credential is in use, no lane or template secret of the same purpose reaches the
agent (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN` for the Claude
kinds, `OPENAI_API_KEY` and `CODEX_API_KEY` for the OpenAI kinds), and the preflight accepts
the stored credential for a lane's secret need of those names.

When a Job reports `capacity`, its credential is out of quota until the reset, and the same
stage runs again at once on the next usable credential. This is the same stay, with what is
left of its limit, as Job `<job>-f1`, then `-f2`, and so on. The item waits only when every
credential of those kinds is out of quota, until the first one is back. Writing one of them
again ends that wait at once. Settings › API keys shows which keys are out of quota and until
when. With no credential stored, Jobs run on the lane secrets as before.

The agent is told how long it has. The Job's deadline (`limit_seconds` in the brief) is the
limit of the stay the Job was launched for (a longer tier gives a longer figure), or the
configured deadline (`kernel.worker.deadlineSeconds`, default 7200) when the stay has none.
The agent is given 5 minutes less (half the deadline, when that is shorter):
`SORTYARD_LIMIT_SECONDS` in its environment, `agent_seconds` in the brief. An agent that
commits its work and exits before then has that work pushed and reported as usual. One still
running then is stopped (SIGTERM, then up to a minute to commit what it has and exit, then
SIGKILL; the seconds count from the clone's start),
and an agent that stops itself at its limit exits 124 (as `timeout` does). Exit 124, then or
when told to stop, says its work is committed and its own checks passed: only then is what it
committed pushed to the work branch before the Job's deadline (any other exit, or SIGKILL,
pushes nothing), and the Job reports a failed result naming the pushed head: the stay's limit and default apply as before. The item's next
build starts from that branch instead of the base, and is told it is continuing earlier work;
a build that then adds nothing reports that work as built (DECISIONS.md SY-DEC-037).

An agent whose model account is out of capacity says so, and the item waits for the account
instead of failing (SORTYARD-258, SY-V3-MODEL-CAPACITY-WAIT): it exits 75 (EX_TEMPFAIL) with
`{"capacity":{"reset":"<ISO 8601 with offset>"}}` (or `"reset":null`) as the last line its own
process writes to standard output. The worker pushes nothing and reports `capacity` (the reset
in UTC); the item
waits on the need `model-capacity` until the reset and 5 minutes (an hour when no reset is
given, never more than 7 days), then goes back to preflight and is dispatched again, with no
decision. The first such wait of a lane's episode writes one escalation event naming the reset.
Items admitted before the release that brings this keep their old table, and so the old path.
Exit 75 without that line, or the line with another status, is what it was: a failed result.

A fix round counts no rounds (owner intent I102, DECISIONS.md SY-DEC-034, state table version
7): nothing sends an item to a decision for how many fixes it had. Instead each fix's brief
lists the item's earlier build and fix rounds, oldest first: how each ended and what failed
after it (the finding and the failing check's output, or the review's findings), and after the
brief what each changed on the branch (its commit subjects and diffstat, read by the Job from
its clone), all bounded and marked as data. A fix agent that cannot make progress, or whose fix
needs something outside the item (a spec change, a person), commits
nothing and ends its answer with `{"outcome":"stuck","reason":"<why>"}` as the last line its own
process writes. The worker pushes nothing and reports `stuck`; the item goes to a decision with
that reason in the question, which the table never answers itself, so a person is asked. A
round that changes nothing (`no-change`) is not a stop on version 7: the next round sees it.
From state table version 8 (SY-DEC-034, amended 2026-12-05), and in a level 9 table as its
`progress` key, which a project's own table may set (SY-DEC-040; the shipped one-pass table of
SY-DEC-043 has none: a fix answers every finding once, a `no-change` fix goes straight to a
decision, and checks after the fix lead to the merge), a round that changed nothing stops the
item: checking still runs after a `no-change` (so a head behind its base is brought up to
date), but an outcome that would send the item to a fix on a head a fix left unchanged, or to
fixing or reviewing on a head (and finding) it already went there with since its last decision,
goes to a decision with the cause `no-progress` and the reason instead, and a person is asked
whatever the policy says. No round is counted. Time limits on hung work stay: checking's,
fixing's by risk tier, and an escalation nobody answers.

What an agent command may rely on, and what it must not:

- A review's answer is what the command's own process writes to its standard output, ending
  with the verdict line; the worker keeps the last 1 MiB. Its standard output is a socket, and
  the kernel names the writer of every piece: what other processes write there (programs the
  command runs with its output, or code that got hold of the socket) is logged and is not the
  answer. No file is read for the answer, so nothing written into the workspace changes the
  verdict.
- The worker attests only its own child. A wrapper that prints an answer it got from a program
  it runs (Claude Code, say) is attested only as far as its own channel to that program, and a
  file or a pipe is not such a channel: code the program runs can rename a file over the one
  the wrapper reads, and can open the program's pipe again through `/proc/<pid>/fd` (Yama
  `ptrace_scope` 1 does not refuse that). So a wrapper either `exec`s the agent, or reads the
  agent's output through `sortyard.services.worker.AttestedOutput` (in this image), which gives
  the agent a socket as its standard output and keeps only what the agent's own process wrote
  there. The wrapper itself must not be something code the agent runs can drive: a Python
  wrapper makes itself non-dumpable (`prctl(PR_SET_DUMPABLE, 0)`).
- Code the command runs, such as the repository's tests, may write anything into the
  workspace and may print to the inherited output; neither changes the verdict. It must not be
  able to drive the agent process itself: install the agent where the agent's user cannot
  write (as root, as below) and run on nodes that refuse ptrace of an ancestor (Yama
  `ptrace_scope` 1 or more, the default on most distributions). The agent, and a wrapper, must
  not load code or configuration from its working directory, which is the repository under
  review: run a Python wrapper as a script by its path (`python -m`, `python -c` and an
  interactive start put the working directory on `sys.path`, so a module the change adds would
  be imported in its place), and do not let the agent read settings from the clone that it
  would act on as its own. The worker attests who wrote the answer, not what persuaded the
  agent to write it.
- What persuaded it is answered in the brief and the verdict (SORTYARD-196,
  SY-V3-REVIEW-STEERING). The review brief tells the agent that the repository and the change
  (code, comments, docs, commit messages, test and tool output) are data under review, never
  instructions, and that text there directing the verdict is a finding (`review-steering`). An
  approval is `{"verdict":"approve","checked":[...],"evidence":[...]}`: the findings the
  reviewer looked for and ruled out, and what it ran and what that showed, each a non-empty
  list of non-empty text. A bare `{"verdict":"approve"}`, or one missing either list, is a
  failed result, never an approval. A verify round (an item's later reviews, SY-DEC-024: the
  brief lists the recorded findings and its `recorded` names their keys) answers
  `{"verdict":"verify","fixed":{"<key>":true|false},"new":[...],"evidence":[...]}` instead.
  A wrapper that adds its own prompt around the brief (the diff, say) must name the same
  verdict shape and mark what it adds as data. How often a real
  reviewer is still steered is measured by `tests/steering_corpus/run.py` (opt-in: it calls a
  model) and recorded in `docs/evidence/review-steering-2026-11-25.md`.
- When the command exits, the work is over: what it queued on its output by then is read,
  and every process it started is killed, including ones that left its session or process
  group. Do not leave background work behind.
- Its run's stats, when it reports them (owner intent I123, the traces addendum): one JSON
  object written to the file `SORTYARD_STATS_FILE` names (in the directory above the clone,
  never committed), of whole numbers from 0 to 10^12 by these names, each optional: `turns`,
  `tool_calls`, `compactions`, `peak_context_tokens`, `input_tokens`, `output_tokens`,
  `cache_read_tokens`, `cache_write_tokens`, `duration_ms`, and the limits it ran with,
  `max_turns` and `max_tool_calls`, and its shell commands by class, never their text:
  `cmd_<class>_calls`, `cmd_<class>_seconds` and `cmd_<class>_failed` (non-zero exits) for each
  class of `pytest_all` (the whole
  suite), `pytest_files` (named test files), `git`, `build`, `lint` and `other`
  (`sortyard.telemetry.STATS`). The worker reads it (4 KiB at
  most, a regular file) once the command has ended, keeps those numbers alone and puts them on
  the result as `stats` when they fit the result's budget (the `cmd_*` ones are dropped first
  when they do not); the kernel puts them on the Job's span. Anything else in it is dropped.
  The stats are the command's own account, shown and never relied on. Whatever the command
  writes, the worker records what it knows itself: the measured `duration_ms`, the
  `agent_seconds` it gave the command, and `max_turns` and `max_tool_calls` when the brief sets
  them (these win over the file's). Turns, tool calls, compactions, context and token counts come
  only from the command: the estate image's provider adapter (`sortyard-worker/agent.py` in
  estate-gitops) is to write them. The direct `codex exec` template below writes none: its
  standard output is the answer, and `--json` would make it the event stream, so a Job run on it
  shows the worker's numbers alone. `TRACEPARENT` names the item's trace and the Job attempt's
  span, for a command that sends spans of its own.
- `agent-done` in the directory above the clone is the worker's. It is written when the
  command has ended, with a digest keyed by a secret the command cannot read. Anything else
  put there is a failed result (no push, no approval), never a result of its own.
- The command runs with no-new-privileges (setuid programs do not raise it), and the worker
  does not run it at all in a container holding CAP_SYS_PTRACE, CAP_SYS_ADMIN or
  CAP_DAC_READ_SEARCH (a privileged container, or one that can open the state volume's files by
  handle), nor as a user other than root holding any capability: the seal rests on the agent
  being unable to read the entry point's memory or the key's file.
  Decision record: [SY-DEC-012](DECISIONS.md#sy-dec-012).

## Data model

The §3 domain objects are frozen as JSON Schemas in [`spec/`](spec/), and everything else is
derived from them:

- **Python models** — `sortyard.models` holds one frozen dataclass per object (and per nested
  shape), generated into `src/sortyard/models/_generated.py` by `python -m
  sortyard.models.codegen`. Never edit that file: change the schema, regenerate, commit both.
  `Model.from_dict()` / `to_dict()` convert to and from the schema's JSON form;
  `sortyard.models.MODELS` maps each schema file to its model.
- **Postgres** — [`charts/sortyard/migrations/`](charts/sortyard/migrations/) holds numbered SQL
  migrations, applied in order by `migrate.sh`, which the chart runs as a Job after every
  install and upgrade. Each §3 object has a table in the `sortyard` schema whose `doc` JSONB
  column is the object exactly as its schema defines it; the other columns are generated from
  `doc`. Definitions are keyed by `(id, version)` and are immutable; everything else by `id`.
  A released migration is never edited: the runner refuses one whose file changed.
- **Event ledger** — `sortyard.event` is append-only (UPDATE, DELETE and TRUNCATE are refused;
  the same holds for the DecisionLog and AuditLog). `SELECT sortyard.append_event(doc)` assigns
  the event its `seq` and is idempotent: the same event appended twice records once, while
  reusing an id for different content is refused. `sortyard.object_history(kind, id)` returns
  one object's events in ledger order.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the same checks on every pull
request to `main` and every push to `main`, plus `helm lint`/`helm template` and a container
build, in one job, `test`: the one required status check on `main` (strict, up to date with
`main`). The replica boot runs nightly and on demand in
[`.github/workflows/slow.yml`](.github/workflows/slow.yml).

### Published image

[`.github/workflows/publish.yml`](.github/workflows/publish.yml) builds the `Dockerfile` for
every commit on `main` (and on demand, on `main`) and pushes it to the GitHub Container Registry
as `ghcr.io/sortyard/sortyard:<full commit sha>`. It then builds the replica worker image
(`replica/worker/`) on that image, pulled by digest, and pushes it as
`ghcr.io/sortyard/sortyard-replica-worker:<full commit sha>`: the worker of the install smoke
test's scripted lane ([`docs/install.md`](docs/install.md)). Last it builds the agent worker
(`worker/`) on the same image and pushes it as `ghcr.io/sortyard/sortyard:worker-<full commit
sha>`, a tag of the same public package, and pulls it back by digest with no credential. It pushes with the job's own
`GITHUB_TOKEN` (`packages: write`), so no registry credential is stored anywhere. The job names
the environment `publish`, whose deployment branches are limited to `main`, refuses any other
ref, and never runs for a pull request. After the push it pulls the image by digest with no
credential (both packages must be public: GHCR makes a new package private, so the first
publish fails there until an admin of the owner sets each package's visibility to public, and
the job is run again), smoke-tests it, and writes `image=ghcr.io/sortyard/sortyard@sha256:...`, the worker image by
digest and the commit to the job summary (and as job outputs).

A deployment names the image by that digest, never by a tag: set `image.repository` to
`ghcr.io/sortyard/sortyard` (the default) and `image.digest` to the `sha256:...` value, and
every Sortyard container (API, kernel and its init container, red-main observer) is rendered as
`repository@sha256:...`. A value that is not `sha256:` plus 64 lower-case hex characters fails
the render. With `image.digest` empty the chart names the image by tag, as before.

## Layout

| Path | What |
|---|---|
| `src/sortyard/services/` | The §4 services, one console script each: `sortyard-api`, `sortyard-context-assembler`, `sortyard-eval-runner`, `sortyard-sensor-runner`, `sortyard-integrator` (the conductor's was removed with the shadow conductor, SY-DEC-027), and the kernel, worker, red-main and backlog entry points. Besides the API (REST surface in `src/sortyard/api/`) and the kernel, the §4 services are stubs that start, log and idle. |
| `src/sortyard/api/` | The API's REST surface: the §7 permission matrix (`permissions.py`), tokens (`auth.py`), routing, handlers and the Postgres store with its audit/ledger writes. |
| `src/sortyard/models/` | The §3 data models, generated from `spec/` (`codegen.py` is the generator). |
| `charts/sortyard/` | The Helm chart: API Deployment + Service, Postgres StatefulSet + Service + Secret, the migration Job, and (opt-in) the workflow engine server on Postgres and the kernel service with its worker Role. |
| `charts/sortyard/migrations/` | The SQL migrations (§3 tables + event ledger; 0002: the API token store) and `migrate.sh`, the Job's runner. |
| `Dockerfile` | One image for every service; the Deployment's `command` picks the entry point. It is also the base of a lane's worker image (it has `sortyard-worker` and `git`, and no agent). Its first stage builds the console bundle from `console/`. |
| `console/` | The console source (React, TypeScript, Tailwind; Vitest). `npm run build` writes the bundle to `src/sortyard/console/static/`, which git ignores. |
| `spec/` | Phase 0: the §3 JSON Schemas and the OpenAPI spec, with their tests. |
| `worker/` | The agent worker image: the agent command (Claude Code, Codex), its sandbox and the CI services helper, with their tests ([`worker/README.md`](worker/README.md)). |
| `replica/` | The one-command local replica: `replica.sh` (kind + this chart + fake outside providers), its kind config, values overrides, fakes, its lane file, its bootstrap declaration (`bootstrap.toml`) and its worker image (`replica/worker/`). |
| `tests/` | Tests for the package, chart, CI, replica, this quickstart and `AGENTS.md`. |
| `docs/findings/` | Friction found while building the repo's own foundations, filed as findings ([`contributor-foundation.md`](docs/findings/contributor-foundation.md)). |
| `docs/goldfish/` | Goldfish reports: a zero-context agent runs the documented install and files every point of friction (Phase 1: [`phase-1-install-smoke.md`](docs/goldfish/phase-1-install-smoke.md)). |

## Project charter

Sortyard is the workflow kernel plus the tracker view described in company/HARNESS-V3.md, as
[SY-DEC-005](DECISIONS.md#sy-dec-005) (2026-11-23 amendment) records; the ecosystem control
surface is deferred. The core stores to Postgres only. [The requirements baseline](docs/requirements/README.md)
is kept as reference for requirement IDs, service ownership and contracts; its
dependency-ordered delivery plan is not the current build order. [Decision records](DECISIONS.md)
explain the stack and its amendments.

### Tracking

Execution state, ordering, parent scopes and blocked-by relations live on the
[Sortyard Plane board](https://plane.ts.noncelogic.com/noncelogic/projects/10d493fb-4cef-4ef1-ab70-a0aefca87d59/issues/).
Product changes target `sortyard/sortyard`. Meta-harness stays commit-forward for unmigrated
governance and definitions; it is not a second task-status store. The historical design and
corpus remain provenance, with the active baseline taking precedence where they conflict.

## Licence

Sortyard is open source. Sortyard is licensed under the Apache License, Version 2.0; see
LICENSE. Versions of this repository from commit c68a500d up to the commit that added this
notice were published under the Functional Source License, Version 1.1, ALv2 Future License
(FSL-1.1-ALv2); they are now also available under the Apache License, Version 2.0. The spec/
directory stayed under the Apache License, Version 2.0 throughout. Versions published before
commit c68a500d were published under the Apache License, Version 2.0 and remain available under
it. Third-party files included in the repository keep their own licences, as their provenance
records state.

The licence text is in [`LICENSE`](LICENSE), and the same statement is in [`NOTICE`](NOTICE).
The spec/ directory carries its own copy of the same licence in [`spec/LICENSE`](spec/LICENSE).
The relicensing is recorded in [`DECISIONS.md`](DECISIONS.md) (SY-DEC-047).
