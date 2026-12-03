# AGENTS.md — Sortyard repo brief

> **Governing scope: [SY-DEC-005](DECISIONS.md#sy-dec-005) (2026-11-23 amendment).** Sortyard is
> the workflow kernel plus the tracker view of company/HARNESS-V3.md. The core stores to
> Postgres only; SY-DEC-004 (Appwrite) no longer applies to it. A durable workflow engine is
> used behind one module, not hand-written. Delivery-plan increments MS1, MS2 and MS6 are
> deferred until the kernel runs one lane. Read that record before any kernel task.

Read this file first. It is meant to be enough, together with the code it points at, for an
agent or a new contributor to make a first change without anyone briefing them. If something
here is wrong or missing, that is a bug: fix it in the same change, or file it (see
[Known gaps](#known-gaps)).

## Requirements reference

The [ecosystem requirements baseline](docs/requirements/README.md), its catalog and its
delivery plan are reference: they keep requirement IDs, acceptance and provenance, but they do
not set the build order, and where they conflict with SY-DEC-005 the decision record wins.
Planned contracts under `docs/requirements/contracts/` are distinct from the implemented
`spec/` contract.

## What this is

Sortyard is a source-available delivery harness: a conductor, a control plane and a task manager,
deployed with one Helm chart. The operator gets a UI for everything and agents get APIs for
everything. The repo is at the **Phase 1 skeleton** stage:

- the six services exist as console scripts of one Python package;
- the API answers `/healthz`, `/readyz` and `/v1/info`, and serves the Phase 1 REST surface
  of `spec/openapi.json` behind bearer tokens and the §7 permission matrix;
- the chart installs the API, Postgres and a schema migration Job, and can add the conductor
  in **shadow mode** (it reads the production conductor's inputs read-only and records what it
  would claim), the workflow engine server on Postgres (`engine.enabled`) and the **kernel
  service** that takes an item from admitted to merged (`kernel.enabled`).

Stack (decided, `DECISIONS.md` SY-DEC-001): Python 3.11+ backend, one package. TypeScript +
React console (not started). Postgres only. Models generated from the JSON Schemas in
`spec/`. Helm.

## Architecture map

How it fits together. Arrows show who calls whom.

```
operator / agents ──HTTP──▶ sortyard-api ──▶ Postgres (schema "sortyard": §3 tables + event ledger)
                                                ▲
                     migration Job (migrate.sh) ┘   applies charts/sortyard/migrations/*.sql
                                                ▲
sortyard-conductor --shadow ──GET only──▶ Plane / pass feed / lane registry (outside providers)
           └──writes DecisionLog + ledger events─┘

With kernel.enabled (it needs engine.enabled):

operator ──admitItem──▶ sortyard-api ──starts the item's workflow──▶ engine server (Temporal)
                             │ (lane files mounted)                    ▲      └─▶ Postgres
                             ▼                                         │ worker + signals
                         Postgres ◀──items, runs, stays── sortyard-kernel ──▶ GitHub (App tokens,
                                                              │                pull requests, merge)
                                       Role in the worker     └─▶ Kubernetes API: one worker Job per
                                       namespace, or a Secret     dispatch (clone, agent, push)
                                       for another cluster
```

Services. Each one is a console script in `pyproject.toml` and a module in
`src/sortyard/services/`. All of them ship in one image (`Dockerfile`); the Deployment's
`command` picks which one runs.

| Console script | Module | State today | Deployed by the chart |
|---|---|---|---|
| `sortyard-api` | `src/sortyard/services/api.py` | health, readiness (Postgres reachable), info, and the Phase 1 REST surface (`src/sortyard/api/`) | always (`charts/sortyard/templates/api.yaml`) |
| `sortyard-conductor` | `src/sortyard/services/conductor.py` | `--shadow` works; without it, a stub | `shadow.enabled=true` (`charts/sortyard/templates/shadow-conductor.yaml`) |
| `sortyard-context-assembler` | `src/sortyard/services/context_assembler.py` | stub | no |
| `sortyard-eval-runner` | `src/sortyard/services/eval_runner.py` | stub | no |
| `sortyard-sensor-runner` | `src/sortyard/services/sensor_runner.py` | stub | no |
| `sortyard-integrator` | `src/sortyard/services/integrator.py` | stub | no |
| `sortyard-kernel` | `src/sortyard/services/kernel.py` | the kernel service (SY-V3-LANE-RUNTIME): the engine worker with every owner of the shipped state table registered, and the observer loop. Reads its settings from the environment and mounted files and exits 2 naming any required one that is missing. Its GitHub port is `src/sortyard/services/github_apps.py` (`Apps`, SY-DEC-022): one App client per `kernel.github.apps` entry plus the default App, each call routed by repository (an exact repository name beats an owner wildcard, else the default); the red-main observer reads through it too. Tests: `tests/test_kernel_service.py`, against the strict fake GitHub with two Apps installed | `kernel.enabled=true` (`charts/sortyard/templates/kernel.yaml`; needs `engine.enabled=true`) |
| `sortyard-worker` | `src/sortyard/services/worker.py` | not a service: what the three containers of a worker Job run. `clone` (holds the token) clones the item's repository; `agent` (no token, no secret volume) runs the configured agent command, told the seconds the Job has in `SORTYARD_LIMIT_SECONDS`, takes a review's answer from what the command's own process wrote to its standard output (a socket whose reader the kernel tells each writer), kills every process the command left, and then seals the exit status and the answer in the sentinel `agent-done` with a digest keyed by a per-Job secret that `clone` made and the command cannot read (SY-DEC-012); `push` (holds the token) acts only on a sentinel with that digest, pushes `sortyard/<item id>` from a clone the agent never touched, or reads the review verdict, and reports one result as its termination message. An agent command may rely on: the brief on standard input, the clone as its working directory, what its own process writes to standard output being a review's answer (output of programs it runs is not), code it runs being unable to change that answer or the sentinel by writing files, nothing it starts outliving it, and no run at all in a container holding CAP_SYS_PTRACE, CAP_SYS_ADMIN or CAP_DAC_READ_SEARCH, or any capability as a user who is not root. A wrapper that relays a program's answer is attested only as far as its own channel to that program: it `exec`s the program or reads it through `AttestedOutput` (never a file or a pipe), and loads no code from its working directory (README, "What an agent command may rely on") | no (the worker launcher creates its Jobs, in the lane's worker image: the Sortyard image, which has `sortyard-worker` and `git`, plus the lane's agent; README "Worker image") |
| `sortyard-red-main` | `src/sortyard/services/red_main.py` | the red-main observer (SY-V3-RED-MAIN-OWNED, SY-DEC-014): for every repository of a watched lane it reads, as the GitHub App, the newest finished run on the default branch (push, schedule or by hand) of each live workflow; a red one newer than the lane's `since` with no open triage item for that repository and workflow is answered by one triage item admitted through the API (`admitItem`); a later red run is recorded on that item as evidence (a `requestItemChange` with the answer `resume`); a green run before it merges withdraws it as moot. The dedup key (repository, workflow) is the item spec's `incident`, read back through the API; an item's id is fixed by the run it answers. It is an API client outside the counted kernel packages; it issues itself short-lived operator tokens for each watched lane's role binding from the database. Tests: `tests/test_red_main.py`, against the strict fake GitHub and the strict fake API (`tests/fake_kernel_api.py`, held to `spec/openapi.json`) | `redMain.enabled=true` (`charts/sortyard/templates/red-main.yaml`; needs `kernel.enabled=true`) |
| `sortyard-exit-report` | `src/sortyard/report/exit_report.py` | not a service: the phase 1 exit report (SY-V3-PHASE1-EXIT). For one project and a time window it reads the ledger and the audit log in a read-only session and prints each item that ended, with its admitted and merged times, its transitions by owner and cause, whether any came from a request or an operator action, and the longest run of merged items with neither | no (run where the database is reachable, e.g. in the kernel pod) |
| `sortyard-release` | `src/sortyard/release/cli.py` | the release side's command line (SY-DEC-018). `probe` is the independent prober (SY-V3-RELEASE-PROBER): it checks a product's sites against its contract (`src/sortyard/release/contracts/<product>.toml`), at their live URLs or one site at a base-URL override (`--site`, `--base-url`: a Container Apps revision label URL), for a named candidate (`--commit`, the full sha) that every site must serve; it prints one JSON result and exits 0 only on `pass` (`fail` and `fail-empty` exit 1). `queue` is the release queue (SY-V3-RELEASE-QUEUE, SY-DEC-020, `src/sortyard/release/service.py`): the engine worker of the release workflow (`src/sortyard/release/queue.py`, task queue `sortyard-release`, one workflow per product, `sortyard-release-<product>`) and the watcher that signals each product's branch head to it. A release takes the newest merge, names the merges and merged pull requests since the last release that succeeded (superseded ones included, a failed release's carried), takes the product's write turn (no run of its deploy workflow queued or in progress), dispatches the product's canary stage (`workflow_dispatch` with `stage` and `sha`; it does not build), reads the run and the image each site's job named in an annotation, and records it succeeded or failed; the next merge releases either way. Configured per product as data (`src/sortyard/release/products/<product>.toml`; walwarden first). It is not the item workflow: an item ends at merge. Tests: `tests/test_release_queue.py`, on a real engine against the strict fake GitHub | no (`probe` runs anywhere that reaches the sites, and the release workflow does not call it yet; `queue` is not deployed yet: both are follow-ups) |
| `sortyard-backlog` | `src/sortyard/services/backlog.py` | not a service: the backlog's command line (SORTYARD-275, SY-DEC-021). `add`, `list`, `show`, `rank`, `admit` and `drop` call the public API only, with `SORTYARD_URL`, `SORTYARD_WORKSPACE` and `SORTYARD_TOKEN` from the environment; the token is masked in everything it prints and is never sent past a redirect. Exits 0 ok, 1 refused, 2 usage. Tests: `tests/test_backlog_cli.py`, against the API service in-process (README, "Backlog") | no (run anywhere that reaches the API) |

The stubs share `src/sortyard/services/_stub.py`. The registry of all six is
`src/sortyard/services/__init__.py` (`SERVICES`).

Packages and directories:

| Path | What lives there |
|---|---|
| `src/sortyard/` | The one Python package (`__version__` in `src/sortyard/__init__.py`). |
| `src/sortyard/services/` | The six services (table above). |
| `src/sortyard/secrets/` | Credential custody (owner intents I96, I98, I106). `slots.py` fixes the four kinds (byos/claude, byos/codex, byok/anthropic, byok/openai) and the files each consumer mounts; a kind holds any number of named credentials, addressed as the slot `<kind>/<name>` (name: 1-40 lower-case letters, digits, inner dashes), and `default_name` is the one a one-credential read takes (the only one, else `default`, else the first by name; choosing among several is a later change). `store.py` is the `CredentialStore` port: `put(slot, files)` (add or rotate), `remove(slot)`, `describe(slot)` and `list(kind)` → `{set, keys, updated_at}` (never a value), and `read(slot)` (a bare kind reads its default), which only kernel-side code (the Codex keeper) may call: the API never does. `kubernetes.py` is the default store: one Secret per kind, `sortyard-credential-<kind with / as ->`, in the worker namespace (`SORTYARD_JOBS_NAMESPACE`), a credential's files under `<name>.<file>` and its write stamp as the label `updated-at.sortyard.io/<name>`; it only gets (metadata only, except `read`) and merge-patches (no create, delete, apply or annotation, so no last-applied copy of a value), and a patch asks for metadata back, so the API never receives a value. The chart makes the four Secrets (ordinary, Opaque, no `data`, `helm.sh/resource-policy: keep`) and gives the API a service account and a Role on exactly those names (get, update, patch), when the workers run in the release's cluster and the store is kubernetes, with the kernel on or `kubernetes` named explicitly; the kernel gets the same `SORTYARD_CREDENTIAL_STORE` and `SORTYARD_JOBS_NAMESPACE`, so a kernel-side read opens the store the API writes. Merge patch rather than get-and-replace because named credentials of a kind share one Secret (I106) and a replace would need sibling values the API may not read. Another store plugs in through the `sortyard.credential_stores` entry point named by `SORTYARD_CREDENTIAL_STORE` (`kernel.credentialStore`, default `kubernetes`); `sortyard-api` refuses to start (exit 2) on an unknown name. Tests: `tests/test_secret_store.py` on `tests/fake_jobs.py`. |
| `src/sortyard/api/` | The API service's REST surface (§4, §7). `permissions.py` is the §7 permission matrix in code (`OPERATIONS`, held to the spec's `x-sortyard-roles` by `tests/test_api_contract.py`). `auth.py` holds bearer tokens: service-account issuance (refusing any token set that could both create and claim tasks) and operator tokens. A binding scoped to a project that names none, and a disabled operator, get no token, and a token of either is refused on every request (`tests/test_api_auth.py`). `routing.py` routes, authenticates and authorizes before any read. `handlers.py` has one function per operation, the backlog's among them (entries written, ranked and read before admission, in `sortyard.backlog_entry`, migration `0006_backlog_entries.sql`; SY-DEC-021). `store.py` is the Postgres access, with the AuditLog and ledger writes every mutation makes. `bootstrap.py` is `sortyard-api --bootstrap FILE`: a deployment's workspace, projects, operators and role bindings from one TOML declaration, through `handlers.validate`, in one transaction; it creates what is missing and refuses, without overwriting, what exists with different content (`tests/test_bootstrap.py`; README, "First operator"). `subscriptions.py` is Settings > Subscriptions' API (owner intents I96, I106): `listSubscriptions` (each byos credential's state, from the store's metadata and `sortyard.credential_status`, whose row is bound to the store write it describes by its `revision`, the sign-in's flow id; never a value) and the Codex sign-in by device code (`startCodexSignIn`, `pollCodexSignIn`, `cancelCodexSignIn`; flows in `sortyard.sign_in_flow`, migration `0012_subscription_sign_in.sql`), which writes the Codex CLI's auth file to `byos/codex/<name>` with the flow id as the write's revision (a poll that wrote it but failed before its records committed is finished by the next one, without the issuer) and answers no token, and the Claude Code sign-in (`startClaudeSignIn`, `pollClaudeSignIn`, `submitClaudeSignIn`, `cancelClaudeSignIn`; migration `0013_claude_sign_in.sql`): the API records the flow and talks to the sign-in Job only through the channel Secret `sortyard-sign-in-claude` (metadata reads, a write-only code), the kernel service starts and stops the Job (`src/sortyard/services/sign_in_launcher.py`; the API holds no Job rights), and the Job (`sortyard-worker sign-in claude`, `src/sortyard/services/claude_signin.py`) runs `claude setup-token` under a pseudo-terminal and writes the token to `byos/claude/<name>` itself (`tests/test_claude_signin.py`, with `tests/fake_claude_cli.py`). They answer for the installation's credential workspace only (`kernel.credentialWorkspace`): unset, 503; another workspace, 404. Its outside reach is `subscription_ports.py` (`Credentials`: the store, the issuer and the Claude channel), served by `src/sortyard/services/codex_auth.py` over HTTP (`SORTYARD_CODEX_ISSUER`) and by `tests/fake_codex.py` in tests (`tests/test_codex_signin.py`). |
| `src/sortyard/engine/` | The durable workflow engine boundary (HARNESS-V3 §3.1): start a workflow, a durable timer, a signal from outside, a retried and recorded step. The **only** package that imports the engine SDK (Temporal; `tests/test_engine_boundary.py` holds this). `testing.py` starts a real engine server for tests. Why Temporal, the versions and the failure-test results: `docs/decisions/workflow-engine.md`. |
| `src/sortyard/kernel/` | The workflow kernel (HARNESS-V3 §3.1). `item_states.toml` is the item state table: every state names its owner, limit, default and reason, and adding a state is a change to that file only. `states.py` loads it and refuses a state that could stall (a missing field, a blocked state, no exit). `item.py` is the one generic workflow that runs the table on `sortyard.engine`: it records each transition, calls the owner step, starts the limit as a durable timer and applies the declared default when the limit passes; a decision always answers in the same pass. Nothing an owner or a signal sends can stop an item: what is not understood counts as no reply, and the limit still applies. An item ends in one of two terminal states: `merged`, or `withdrawn` (SY-V3-ITEM-WITHDRAW), which is reached only as the decision's answer `withdraw` and never carries the merged lifecycle kind. |
| `src/sortyard/kernel/ledger.py` | The kernel's projection in Postgres (HARNESS-V3 §3.2; migration `0003_kernel_items.sql`): items, runs and links, each row carrying the tenant (`workspace_id`), beside the event ledger. `Ledger.record` is the item workflow's record step: one database call writes the item row, its run rows and one ledger Event together. `Ledger.escalate` appends an escalation Event about an item without changing its state, once per transition. `queue` and `timeline` are two of the tracker view's reads (`getProjectQueue`, `getItemTimeline`; `getItem`, one item with its spec, lane, repository, links and state, and `listItems`, every item of a project with its state, state kind and lane, ended ones included and filtered by state kind, are read in `src/sortyard/api/handlers.py`). An item blocked by a withdrawn item stays in the queue, with that blocker named in `ended_blockers`. Nothing writes item state any other way: the database refuses a direct update, and `requestItemChange` sends the workflow a signal instead. |
| `src/sortyard/kernel/preflight.py` | Capabilities and preflight. `capabilities.py` loads a lane capability file (HARNESS-V3 §3.3; format shown by `lane_example.toml`): worker and CI image by digest (or, with `ci = "checks"`, no CI image: the lane's CI is the checks its repositories name, on its runner pool), repositories, secrets, services, runner pool and the resolver of a failed need. It refuses a worker image digest that differs from the CI image digest, a CI image beside `ci = "checks"`, a secret marked optional, and a task need the lane does not declare. `preflight.py` is the `capability-checker` and `need` owners (`Preflight`): one probe per need through the `Probe` interface, each result recorded; a failed probe dispatches no build, opens or joins the one open capability-gap item for that need (`GapRegistry`), and `close_gap` sends every linked item back to preflight. Real probes (GitHub, secret store, cluster) are adapters outside the kernel. |
| `src/sortyard/kernel/admission.py`, `scheduler.py`, `observer.py`, `store.py`, `policy.py` | The lane runtime's kernel side (SY-V3-LANE-RUNTIME; migration `0004_lane_runtime.sql`). `admission.py` checks an item (outcome, a named acceptance test, lane, declared needs, resolving links, risk tier) and writes the item, its links and its spec, or nothing; the API's `admitItem` calls it and starts the workflow in the same transaction. `scheduler.py` is the owner of `admitted`: an item is dispatched when its blockers are merged and its lane (`slots` in the capability file) has a free slot, the grant being a row written under a lane lock; the slot is free again when the item ends, merged or withdrawn. `store.py` reads specs and the open stays (dispatch number, action, detail on `item_run`) and is the Postgres `GapRegistry` and probe-result sink. `observer.py` is the polling loop: each pass asks every open stay's owner for an outcome and sends it with the stay's dispatch number; it holds no state. `policy.py` loads the decision policy that the decision step consults (`decision_policy.toml`, shipped with two rules: a `withdraw` request sent with the role operator is answered `withdraw`, and a `recheck` request sent with the role operator is answered `recheck`, which leads to `checking` (SY-V3-RED-FIXED-ON-BASE); a policy file that replaces it must carry those rules itself). Admission refuses an id that was withdrawn. |
| `src/sortyard/lane/runtime.py` | Puts a lane together (`build`): every owner of the shipped table on one database, GitHub port and jobs port, the looks the observer uses, and opening an item's pull request once its build is observed. A pull request the ci-adapter or the merge-adapter finds closed unmerged is opened again in that pass, once per branch (their owner calls and looks both go through `reopened`; `find_pull` counts the branch's pull requests closed unmerged in the list it already reads); closed again after that, the state answers with the finding "pull request closed unmerged again", and when GitHub refuses with a 422 (its branch is gone, say) with GitHub's refusal as the finding (`red` in checking, `conflict` in merging) instead of waiting out its limit (SY-V3-CLOSED-PULL). Its record step also cleans up after an item that ends without merging: it records the transition with what the item left (`left_open`: its branch, and its pull request open, merged with its commit, closed, none, or not read), in the item row and in the ledger Event, then deletes the item's Jobs and per-job secrets (before recording, when GitHub was not read, so that a retry reads again; after `UNREAD_FIRST_AFTER` it records "not read" first, so the item ends and frees its lane slot); the engine retries the step (one second, doubling to 100) until it succeeds, or until a delete is still refused `CLEANUP_ESCALATE_AFTER` (900 seconds) after the item ended: then `Ledger.escalate` appends one escalation Event to the item's timeline (transition `escalation`, facts `job_cleanup_refused`, the last error, and `jobs`, the item's Job label) and the step stops, leaving the Jobs to whoever answers it (SY-V3-CLEANUP-ESCALATES). |
| `src/sortyard/lane/` | Lane adapters: the ports a lane's work runs on (HARNESS-V3 §3.1, §3.3). `github.py` is the GitHub port (`GitHub`, a Protocol; `HttpGitHub`, the real client as a GitHub App; the kernel runs `sortyard.services.check_output.CheckOutput`, the same client plus `failed_output`, which puts the failed checks' output (bounded, marked as data) in a red verdict for the fix brief; a client without it, `HttpGitHub` alone, gives a red verdict whose output says it was not read) and what runs on it: `CiAdapter` (owner `ci-adapter` of `checking`), `MergeAdapter` (owner `merge-adapter` of `merging`) and `RepositoryProbe` (the preflight probe of a `repository` need). There is no webhook receiver: an owner answers at once when GitHub already knows, else leaves the stay open, and `observe` is the same look for a poller. Checking writes one thing: a red head's branch is updated from its base (`update-branch`) and the stay waits for the new head's checks; GitHub refusing (422: nothing to update, a conflict) answers red, so a check whose cause is already fixed on the base runs again rather than going to a fix (SY-V3-RED-FIXED-ON-BASE). Merging never waits on what cannot clear by itself: a branch behind its base is updated at once, merges of the base on top of the reviewed commit need no new review, any other new commit answers `moved` (back to `checking`), and what only a change to the pull request can clear answers `conflict` with a stable finding. The pull request of an item is found by its branch, `sortyard/<item id>` (`branch_of`, which the worker launcher uses too); `permissions_for` is the one rule for when a token asks for the workflows permission. Tests run the real client against `tests/fake_github.py` over HTTP; the fake and the client are held to GitHub's published API description, vendored in `tests/contracts/github/` (`tests/test_github_contract.py`). |
| `src/sortyard/lane/jobs.py`, `src/sortyard/lane/worker.py` | The worker launcher. `jobs.py` is the jobs port (`Jobs`) and its Kubernetes client on the standard library (`KubeJobs`): launch a Job with its brief (a ConfigMap) and its per-job secret, read its phase and termination message, refresh the secret's token, delete a Job with what it created, and delete an item's earlier dispatches by label. `worker.py` is the `executor` and `reviewer` owners (`Launcher`): one Job per dispatch under a name derived from tenant, item and dispatch, so a repeated call launches none and nothing is kept in memory; a launch first deletes the item's earlier Jobs; the Job's deadline is the stay's limit (`limit_seconds` of the owner call), and the brief (`limit_seconds`) and the agent container (`SORTYARD_LIMIT_SECONDS`) carry the same figure. `Launcher.observe` turns a finished Job into the state's outcome, replaces an ageing token while the Job runs and deletes the per-job secret when it ends; `probes` gives the preflight its `secret`, `service` and `worker-image` probes. The fake Kubernetes API server for tests is `tests/fake_jobs.py`, held to the OpenAPI fragment in `tests/contracts/kubernetes/`. |
| `src/sortyard/report/` | Reports read from the kernel's ledger; nothing in it writes. Not kernel, so not counted by SY-DEC-010. `exit_report.py` is `sortyard-exit-report` (table above). |
| `src/sortyard/release/` | The release side (HARNESS-V3 §3.4; DECISIONS.md SY-DEC-018). Not kernel, so not counted by SY-DEC-010: no counted package imports it, and of them it imports only `sortyard.engine` (it shares the engine, SY-DEC-018) and `sortyard.lane` (the GitHub App client), as the red-main observer does (SY-DEC-020; `tests/test_kernel_size.py`). `contract.py` loads a product's contract (`src/sortyard/release/contracts/walwarden.toml` is the first and shows the format: per site, its live URL, its checks, each a path, a status and the substrings, ordered lines and headers its answer must hold, marked `always`, `live` or `override`, and the plain-text path where the site serves its full commit sha, compared whole) and refuses one that would check less than it says. `prober.py` is the prober: every request, status, marker, line, header and the commit served is one assertion; a target that does not answer fails; a target with no check to apply, or no assertion at all, is `fail-empty`, never a pass. `web.py` is its read-only HTTP port (`HttpSite`: GET only, no redirect followed). Tests: `tests/test_release_prober.py` and `tests/test_release_contract.py`, against `tests/fake_site.py` (a strict fake site over real HTTP) serving the snapshot of what walwarden's sites served, vendored in `tests/contracts/walwarden/`. The release queue (SY-V3-RELEASE-QUEUE, SY-DEC-020): `config.py` loads a product's release configuration (`src/sortyard/release/products/walwarden.toml` is the first); `github.py` is its GitHub port (`ReleaseGitHub`; `HttpReleaseGitHub`, held with the fake GitHub to the vendored GitHub description like the lane's port); `queue.py` is the release workflow and its steps; `service.py` is `sortyard-release queue`. Tests: `tests/test_release_queue.py`, on a real engine against `tests/fake_github.py`. |
| `src/sortyard/console/` | The console's built bundle (SY-DEC-023): `static/` (index.html, hashed assets with `.gz` siblings) and `MANIFEST.json`, written by `npm run build` in `console/`; never edit by hand. Shipped as package data. Tests: `tests/test_console_bundle.py`, `tests/test_console_build.py` (runs `scripts/console-ci.sh`). |
| `console/` | The console source: Vite, React 19, TypeScript, Tailwind 4, Vitest, exact versions in `package-lock.json`. `npm run build` rebuilds the bundle. |
| `src/sortyard/shadow/` | The shadow conductor. `sources.py` holds the read-only input adapters (`SnapshotSource`, `PlaneSource`; every HTTP call goes through `ReadOnlyHttp`, which allows GET only). `board.py` holds the queue snapshot model. `evaluate.py` holds the claim decision, a pure function. `ledger.py` writes the DecisionLog. |
| `src/sortyard/models/` | The §3 domain models. `_generated.py` is generated by `codegen.py` from `spec/*.schema.json`; **never edit it by hand**. `_runtime.py` is the base `Model` (`from_dict`/`to_dict`). |
| `spec/` | The frozen contract: one JSON Schema per §3 object, plus `spec/openapi.json`. Their tests are `spec/test_schemas.py` and `spec/test_openapi.py`. Conventions are in `spec/NOTES.md`; the §7 permission matrix, summarised, is `spec/PERMISSIONS.md`. |
| `charts/sortyard/` | The Helm chart. It has **one** values file, `charts/sortyard/values.yaml`. Templates: API, Postgres (StatefulSet + Secret), the migration Job, the shadow conductor, and with `engine.enabled=true` the workflow engine server on Postgres (`charts/sortyard/templates/engine.yaml`: Deployment, Service and a schema Job running `charts/sortyard/engine/setup.sh`). `replica/engine_server.py` runs that rendered server with docker for `tests/test_engine_server.py` (the four failure tests against the server on Postgres; skipped unless `SORTYARD_ENGINE_SERVER_TARGET` is set, required in `slow.yml`). With `kernel.enabled=true` (which needs the engine) `charts/sortyard/templates/kernel.yaml` adds the kernel service: one Deployment (one replica; its init container runs `charts/sortyard/kernel/wait_engine.py` until the engine answers), its ServiceAccount, two ConfigMaps of files rendered from values (the lane capability files, which the API mounts too, and the worker configuration and decision policy), and a Role and RoleBinding in the worker namespace that grant exactly what the jobs port calls (`tests/test_chart.py` runs the port against the fake API server and compares). With `kernel.workers.sameCluster=false` the worker Jobs run in another cluster, reached through a Secret (`server`, `token`, `ca.crt`), and no Role is rendered. With `redMain.enabled=true` (which needs the kernel) `charts/sortyard/templates/red-main.yaml` adds the red-main observer: one Deployment with no service-account token and its watch file. Every credential is a required Secret reference: the render fails without it. With `image.digest` set (`sha256:` plus 64 hex characters, or the render fails) every Sortyard container is named `repository@sha256:...` and no tag is rendered. |
| `charts/sortyard/migrations/` | Numbered SQL migrations plus `migrate.sh`, their runner (the Job's command, and what the tests run). |
| `replica/` | The one-command local replica (see [Local replica](#local-replica)): `replica/replica.sh`, the kind config, replica values, and fake outside providers in `replica/fakes/` (Plane and the pass log: `replica/fakes.yaml`; GitHub's API and git hosting: `replica/fakes/fake_github_host.py`, `replica/fake-github.yaml`). For the kernel: the lane capability file `replica/lane.toml`, the worker image `replica/worker/` (the Sortyard image plus a scripted agent) `replica/bootstrap.toml`, the declaration `sortyard-api --bootstrap` makes the replica's workspace, project and operator from, and `replica/admit.py`, which gets a token for the declared binding and admits an item through the API from inside the API pod. |
| `tests/` | Tests for the package, chart, CI, replica, docs and this brief. `tests/pg.py` gives tests a throwaway Postgres. |
| `docs/` | Reports and findings. `docs/goldfish/` holds zero-context install runs; `docs/findings/` holds friction found building the repo itself. |
| `.github/` | CI. `.github/workflows/ci.yml` runs one job, `test`, on every pull request to main and every push to main: lint, typecheck, tests (with a real Postgres and helm), spec tests, chart lint/render and the image build. `.github/workflows/slow.yml` boots the replica nightly and on demand, outside the merge gate. `.github/workflows/publish.yml` pushes the image for every commit on main (and on demand) to the deployer's registry and reports its digest; it never runs for a pull request. |
| `DESIGN.md`, `DECISIONS.md`, `MILESTONES.md`, `CORPUS.md` | The design record: architecture (§4), stack decision, the phase plan, and the milestone corpus (M1.x items). Read the relevant section before changing behaviour. |

Data flow worth knowing before you touch it:

- **Schema first.** To change a domain object, edit `spec/<object>.schema.json`, run
  `python -m sortyard.models.codegen`, and commit both files. CI fails on drift.
- **Database.** Every §3 object has a table in schema `sortyard`. Its `doc` JSONB column holds
  the object exactly as the schema defines it; the other columns are generated from `doc`.
  `sortyard.event`, `sortyard.decision_log` and the audit log are append-only: the database
  refuses UPDATE/DELETE/TRUNCATE. Append through `SELECT sortyard.append_event(doc)`.
- **Migrations are immutable once released.** Add `charts/sortyard/migrations/NNNN_name.sql`.
  Never edit an applied file: `migrate.sh` refuses one whose sha256 changed.
- **The shadow never writes outside its own database.** It holds no write credential and no
  Kubernetes token. Keep it that way: tests assert GET-only.

## Build loop

Python 3.11+. These are the commands CI runs, in its order:

```sh
python3 -m venv .venv && . .venv/bin/activate   # "ensurepip is not available"? see below
pip install -e '.[dev]'
python -m sortyard.models.codegen --check       # generated models match spec/
ruff check . && ruff format --check .           # lint + format (line length 100)
mypy                                            # strict: src/, tests/, replica/, the chart's kernel script
pytest tests                                    # chart/replica-render tests need helm; DB tests need Postgres
```

If the host Python has no `venv`/`pip` (Debian/Ubuntu without `python3-venv`):
`python3 -m venv --without-pip .venv && . .venv/bin/activate && curl -fsSL https://bootstrap.pypa.io/get-pip.py | python`.

Engine tests (`tests/test_engine_failure.py`) run a real engine server as a child process and
need no cluster. The server binaries are not Python packages: the SDK downloads them on first
use from `temporal.download` and caches them in the system temporary directory
(`docs/decisions/workflow-engine.md`). Without that reach the engine tests fail; they do not skip.

The worker tests (`tests/test_worker_entry.py`, `tests/test_lane_worker.py`) run `git` against
repositories they create on disk; they need `git` on PATH and no network.

Database tests (`tests/test_migrations.py`, parts of `tests/test_shadow.py`) are skipped unless
`psql` is on PATH and `PGHOST` points at a Postgres where you may create databases. Each run
creates and drops its own database. They need a host `psql` client (`postgresql-client` on
Debian/Ubuntu, `libpq` on Homebrew):

```sh
docker run -d --name sortyard-pg -e POSTGRES_PASSWORD=pw -p 5432:5432 postgres:16-alpine
PGHOST=localhost PGUSER=postgres PGPASSWORD=pw pytest tests
```

CI sets `SORTYARD_REQUIRE_HELM=1` and `SORTYARD_REQUIRE_POSTGRES=1`. With those set, a
missing tool fails the run instead of skipping tests. Set them locally to get CI's behaviour.

`pytest spec` runs the Phase 0 seed tests; CI gates on it.

The one required status check on `main` is `test` (the one job in `ci.yml`), strict: a pull
request must be up to date with `main` before it merges (policies/placement-defaults.yaml#gates).
Every check `main` runs is that job, so it is proven on the pull request first. Keep
`ci.yml` to that one job; put a slow suite in `slow.yml` (nightly and on demand) instead.
`tests/test_ci.py` holds this.

One other job runs on `main` and cannot run for a pull request: `publish.yml` builds the
`Dockerfile` (the one `test` built and smoke-tested on the pull request) and pushes it as
`ghcr.io/<owner>/sortyard:<commit sha>`, logging in to ghcr.io with the job's own
`GITHUB_TOKEN` (`packages: write`; no stored credential). The job names the environment
`publish`, whose deployment branches are limited to `main` (a repository setting), and its
first step refuses any other ref. It then pulls the image by digest, smoke-tests it, builds
`replica/worker` on it and pushes that as `ghcr.io/<owner>/sortyard-replica-worker:<commit
sha>`, and reports both images by digest in the job summary and as job outputs. It is not a
required check, and its push is first exercised on `main`. `tests/test_workflows.py` holds its
triggers, its permissions, its environment, the one pinned action and which steps hold the
token, and runs the job's scripts against a stand-in `docker` to hold what is built, pushed,
pulled and reported.

## Local replica

One command boots the deployment's shape on a throwaway kind cluster:

```sh
./replica/replica.sh up        # a few minutes cold (it pulls the engine images), less on re-run
```

It needs Docker, kind, kubectl, helm and curl. Tested with kind v0.25.0, kubectl v1.31.4 and
helm v3.16.3. `./replica/replica.sh check` lists anything missing or too old, with install
links, and changes nothing. Then `up`:

1. creates the kind cluster `sortyard` from `replica/kind.yaml` (the node image is pinned by
   digest);
2. builds the one image and tags it by content, so a re-run rolls out your change, and the
   replica's worker image on top of it (`replica/worker/`: the image plus a scripted agent),
   and loads both; the lane file names the worker image by the digest the node holds it under;
3. deploys the **fake outside providers** from `replica/fakes.yaml`:
   `replica/fakes/fake_plane.py` serves Plane's REST API and the production conductor's pass
   log from `replica/fakes/fixtures.json`. It also adds the lane registry ConfigMap and a
   random read-only Plane API key Secret, which the fake enforces;
   and **GitHub**, from `replica/fake-github.yaml`: `replica/fakes/fake_github_host.py` serves
   GitHub's REST API with the tests' strict fake (`tests/fake_github.py`) and git over HTTP
   on a bare repository, behind a GitHub App key Secret made for the cluster;
4. installs **`charts/sortyard` itself**, with `replica/values.yaml` layered on top. That file
   only enables the shadow (pointed at the fakes), the engine and the kernel (pointed at the
   fake GitHub, with the scripted agent's commands) and shrinks the volume. Topology, Services,
   Secrets and the kernel's Role are the chart's own;
5. smoke-tests the result: `/healthz`, `/readyz` and `/v1/info` through the API Service;
   migrations recorded; the engine answers; the shadow records both fixture passes in the
   DecisionLog; the fake saw zero writes and zero unauthenticated reads;
6. runs the **lane**: makes the workspace, project and operator with `sortyard-api --bootstrap`
   (from `replica/bootstrap.toml`), admits an item through the API and waits until it is merged, in Sortyard
   and as a pull request on the fake GitHub of the commit a real worker Job pushed; then admits
   a second item, deletes the kernel pod while its build Job runs, and waits until that one is
   merged too.

Other commands:

```sh
./replica/replica.sh smoke     # re-run the smoke test
./replica/replica.sh lane      # run the lane again: two more items, one kernel pod deleted
./replica/replica.sh forward   # API on http://localhost:8080 (foreground: use a second terminal)
./replica/replica.sh logs api  # follow a component (default: shadow-conductor)
./replica/replica.sh status    # pods, jobs, Helm release
./replica/replica.sh down      # delete the cluster
```

The Helm NOTES printed during `up` show bare `kubectl` commands; with the replica, add
`--context kind-sortyard` (or use the subcommands above). `down` keeps the built images
(`docker image prune` / `docker rmi` to reclaim them). Every kubectl and helm call is pinned to the `kind-sortyard` context, so the script never acts
on your current kube-context. `SORTYARD_REPLICA_CLUSTER`, `SORTYARD_REPLICA_NAMESPACE` and
`SORTYARD_REPLICA_TIMEOUT` override the defaults. Database shell:
`kubectl --context kind-sortyard -n sortyard exec -it statefulset/sortyard-postgres -- psql -U sortyard sortyard`.

**Published images, and an existing cluster** (the install smoke test, `docs/install.md`):
`SORTYARD_IMAGE` and `SORTYARD_REPLICA_WORKER_IMAGE`, both by digest (the `publish` run's
output), make `up` build and load nothing; the cluster pulls them. Adding
`SORTYARD_REPLICA_CONTEXT=<kube-context>` puts the replica into that existing cluster instead of
a kind cluster, in its own namespace (default `sortyard-smoke`), which `up` creates and labels
`sortyard.ai/replica=true`; `down` then uninstalls the release and deletes that namespace, and
refuses one without the label. That mode needs kubectl, helm, curl and openssl, not Docker or
kind; the context is pinned the same way.

The replica follows the chart. When the chart gains a component, the replica gets it for
free. When a component gains a new **outside** dependency (a git host, model provider or
object store), add a fake for it under `replica/fakes/` and wire it in
`replica/fakes.yaml`. Never stub out Sortyard's own components.

## Making a change

1. Find the owning module in the [Architecture map](#architecture-map), and the design section
   it implements (the module docstrings cite `§n`).
2. **Write the failing test first** in `tests/test_<area>.py`. Tests are acceptance-style:
   each file's docstring states the acceptance it holds. Look at the neighbours before adding
   one.
3. Make it pass. Run the [Build loop](#build-loop). If you touched the chart, a service, the
   Dockerfile or the migrations, also run `./replica/replica.sh up`.
4. Update the docs the change makes wrong: `README.md`, this file, and the chart's
   `values.yaml` comments. `tests/test_readme.py` and `tests/test_agents_md.py` check parts of
   them.

Worked example (a first change): make `/v1/info` report something new.

- Test: add an assertion in `tests/test_api.py`, which starts the server on a free port.
- Code: `Handler.do_GET` in `src/sortyard/services/api.py`.
- Check: `pytest tests/test_api.py`, then `./replica/replica.sh up`. Run
  `./replica/replica.sh forward` in a second terminal and `curl localhost:8080/v1/info`.

## Conventions

- **Typing.** Strict mypy. `from __future__ import annotations` at the top of every module with code.
  No `Any` where a real type is known.
- **Style.** ruff (rules E, F, W, I, B, UP, SIM, RUF), line length 100, formatted by
  `ruff format`. Module docstrings explain *why*, and cite the design section.
- **Dependencies.** Runtime: `psycopg[binary]`, `jsonschema`, `pyyaml` (the backlog command
  line's entry files and output) and `temporalio` (imported only by `src/sortyard/engine/`). `cryptography` signs the GitHub App token and is imported only by
  `src/sortyard/lane/github.py` (SY-DEC-008). Dev extras: `pyproject.toml`. Don't add
  one without a reason the change needs.
- **Configuration.** Services read `SORTYARD_*` environment variables (documented in each
  service's docstring). The chart is the only place they are set in a deployment, from the one
  `charts/sortyard/values.yaml`. A second values file in the chart is refused by a test.
- **Kernel size.** The hand-written kernel (`src/sortyard/engine`, `kernel` and `lane`) is
  measured in lines of Python as `wc -l` counts them ([SY-DEC-010](DECISIONS.md)) for win
  criterion 10 of HARNESS-V3, judged at the project's verdict. No change is gated on the count
  (SY-DEC-026): a pull request is not refused, and a review does not raise a finding, for the
  lines it adds. `python -m tests.test_kernel_size` prints the figure by package, with code
  lines beside it. A new failure class is still a row in `item_states.toml` or
  `decision_policy.toml`, not a module. `src/sortyard/services` imports the kernel, so it holds
  wiring and entry points only: a state, an owner, an adapter, a decision or a retry belongs in
  `engine`, `kernel` or `lane`. The one exception is recorded: `src/sortyard/services/red_main.py`
  (SY-DEC-014) is a client of the public API, not part of the kernel: it holds no item state and
  admits and asks only through the API, as any operator tool could.
- **Generated code.** `src/sortyard/models/_generated.py` comes only from `codegen.py`.
- **Security posture.** Read-only adapters, least privilege (`runAsNonRoot`, read-only root
  filesystem, dropped capabilities, no service-account token unless needed). Secrets come in by
  `secretKeyRef`, never as values in a template.
- **Commits/PRs.** One task per change. Leave unrelated cleanups for their own change.

## Known gaps

Read these before you trust a green run.

- `/readyz` checks that a Postgres answers, not that the API can log in (goldfish GF1-07).
- Operator tokens are an interim credential (`sortyard-api --issue-operator-token`) until
  OIDC sessions land, and so is the way a deployment gets its first operator
  (`sortyard-api --bootstrap`). The bootstrap creates and never changes or removes: an object
  that differs from the file is refused, and is changed through the API.
- The chart deploys the API, the shadow conductor, the engine server and the kernel service.
  The four other services are stubs with no Deployment.
- The kernel's Role cannot limit a Secret read to metadata, which is all the jobs port asks
  for: Kubernetes RBAC grants `get` on a Secret whole. It is limited to the worker namespace.
- A worker cluster other than the release's is reached with a `server`/`token`/`ca.crt` Secret,
  not a kubeconfig file: the kernel service reads those three settings and no kubeconfig.
- The replica's fake GitHub records a merge without moving the git repository's base branch,
  so every replica item builds on the seed commit; and the replica's lane runs no checks
  (`checks = []`), so `checking` passes at once there. Fix and red-check paths are covered by
  `tests/test_lane_runtime.py`, not by the replica.
- walwarden serves no `/commit.txt` yet (WALWARDEN-248), so the release prober cannot show which
  revision answers and every walwarden probe fails its commit assertion until it does
  (`src/sortyard/release/contracts/walwarden.toml`). The walwarden contract copies the
  robots.txt lines verifyLiveSites derives from walwarden's seoRoutes; it is held to a snapshot,
  so a change on the walwarden side shows only when the probe fails.
- Friction found building the replica and this brief:
  `docs/findings/contributor-foundation.md`. The goldfish install run:
  `docs/goldfish/phase-1-install-smoke.md`.
