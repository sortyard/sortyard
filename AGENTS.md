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

- five §4 services exist as console scripts of one Python package (the conductor's,
  `sortyard-conductor`, is retired: SY-DEC-027);
- the API answers `/healthz`, `/readyz` and `/v1/info`, and serves the Phase 1 REST surface
  of `spec/openapi.json` behind bearer tokens and the §7 permission matrix;
- the chart installs the API, Postgres and a schema migration Job, and can add the workflow
  engine server on Postgres (`engine.enabled`) and the **kernel service** that takes an item
  from admitted to merged (`kernel.enabled`).

Stack (decided, `DECISIONS.md` SY-DEC-001): Python 3.11+ backend, one package. TypeScript +
React console (not started). Postgres only. Models generated from the JSON Schemas in
`spec/`. Helm.

## Architecture map

How it fits together. Arrows show who calls whom.

```
operator / agents ──HTTP──▶ sortyard-api ──▶ Postgres (schema "sortyard": §3 tables + event ledger)
                                                ▲
                     migration Job (migrate.sh) ┘   applies charts/sortyard/migrations/*.sql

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
| `sortyard-context-assembler` | `src/sortyard/services/context_assembler.py` | stub | no |
| `sortyard-eval-runner` | `src/sortyard/services/eval_runner.py` | stub | no |
| `sortyard-sensor-runner` | `src/sortyard/services/sensor_runner.py` | stub | no |
| `sortyard-integrator` | `src/sortyard/services/integrator.py` | stub | no |
| `sortyard-kernel` | `src/sortyard/services/kernel.py` | the kernel service (SY-V3-LANE-RUNTIME): the engine worker with every owner of the shipped state table registered, and the observer loop. Reads its settings from the environment and mounted files and exits 2 naming any required one that is missing. Its GitHub port is `src/sortyard/services/github_apps.py` (`Apps`, SY-DEC-022): one App client per `kernel.github.apps` entry plus the default App, each call routed by repository (an exact repository name beats an owner wildcard, else the default); the red-main observer reads through it too. Tests: `tests/test_kernel_service.py`, against the strict fake GitHub with two Apps installed | `kernel.enabled=true` (`charts/sortyard/templates/kernel.yaml`; needs `engine.enabled=true`) |
| `sortyard-worker` | `src/sortyard/services/worker.py` | not a service: what the three containers of a worker Job run. `clone` (holds the token) clones the item's repository (a build at the item's branch when that holds earlier work, else at the base: SY-DEC-037); `agent` (no token, no secret volume) runs the configured agent command, told the seconds it has in `SORTYARD_LIMIT_SECONDS` and stopped there (SIGTERM, a grace, SIGKILL; a stopped build's commits are pushed only when it exits 124), takes a review's answer from what the command's own process wrote to its standard output (a socket whose reader the kernel tells each writer), kills every process the command left, and then seals the exit status and the answer in the sentinel `agent-done` with a digest keyed by a per-Job secret that `clone` made and the command cannot read (SY-DEC-012); `push` (holds the token) acts only on a sentinel with that digest, pushes `sortyard/<item id>` from a clone the agent never touched (a build or fix stopped at its limit too, then reporting a failed result), or reads the review verdict, and reports one result as its termination message. An agent command may rely on: the brief on standard input, the clone as its working directory, what its own process writes to standard output being a review's answer (output of programs it runs is not), code it runs being unable to change that answer or the sentinel by writing files, nothing it starts outliving it, and no run at all in a container holding CAP_SYS_PTRACE, CAP_SYS_ADMIN or CAP_DAC_READ_SEARCH, or any capability as a user who is not root. A wrapper that relays a program's answer is attested only as far as its own channel to that program: it `exec`s the program or reads it through `AttestedOutput` (never a file or a pipe), and loads no code from its working directory (README, "What an agent command may rely on") | no (the worker launcher creates its Jobs, in the lane's worker image: the Sortyard image, which has `sortyard-worker` and `git`, plus the lane's agent; README "Worker image") |
| `sortyard-red-main` | `src/sortyard/services/red_main.py` | the red-main observer (SY-V3-RED-MAIN-OWNED, SY-DEC-014): for every repository of a watched lane it reads, as the GitHub App, the newest finished run on the default branch (push, schedule or by hand) of each live workflow; a red one newer than the lane's `since` with no open triage item for that repository and workflow is answered by one triage item admitted through the API (`admitItem`); a later red run is recorded on that item as evidence (a `requestItemChange` with the answer `resume`); a green run before it merges withdraws it as moot. The dedup key (repository, workflow) is the item spec's `incident`, read back through the API; an item's id is fixed by the run it answers. It is an API client outside the counted kernel packages; it issues itself short-lived operator tokens for each watched lane's role binding from the database. Tests: `tests/test_red_main.py`, against the strict fake GitHub and the strict fake API (`tests/fake_kernel_api.py`, held to `spec/openapi.json`) | `redMain.enabled=true` (`charts/sortyard/templates/red-main.yaml`; needs `kernel.enabled=true`) |
| `sortyard-exit-report` | `src/sortyard/report/exit_report.py` | not a service: the phase 1 exit report (SY-V3-PHASE1-EXIT). For one project and a time window it reads the ledger and the audit log in a read-only session and prints each item that ended, with its admitted and merged times, its transitions by owner and cause, whether any came from a request or an operator action, and the longest run of merged items with neither | no (run where the database is reachable, e.g. in the kernel pod) |
| `sortyard-backlog` | `src/sortyard/services/backlog.py` | not a service: the backlog's command line (SORTYARD-275, SY-DEC-021). `add`, `list`, `show`, `rank`, `admit` and `drop` call the public API only, with `SORTYARD_URL`, `SORTYARD_WORKSPACE` and `SORTYARD_TOKEN` from the environment; the token is masked in everything it prints and is never sent past a redirect. Exits 0 ok, 1 refused, 2 usage. Tests: `tests/test_backlog_cli.py`, against the API service in-process (README, "Backlog") | no (run anywhere that reaches the API) |
| `sortyard` | `src/sortyard/services/cli.py` | not a service: the operator's command line for an item's work (owner intent I123, the job-log addendum). `sortyard logs ITEM [--dispatch N] [--follow]` prints a dispatch's worker Job log through `getItemLog`, every page (default: the item's open build, fix or review, else its latest dispatch with a log); `--follow` reads again until the Job has ended and its last line is printed, then exits 0, or exits 3 saying why when the log ended incomplete. Same settings, token masking and exit codes as `sortyard-backlog`. Test: `tests/test_job_log.py`, against the real API and kernel services in-process | no (run anywhere that reaches the API) |

The stubs share `src/sortyard/services/_stub.py`. The registry of the five §4 services is
`src/sortyard/services/__init__.py` (`SERVICES`); the conductor's entry point,
`sortyard-conductor`, is retired with the shadow conductor (SY-DEC-027).

Packages and directories:

| Path | What lives there |
|---|---|
| `src/sortyard/` | The one Python package (`__version__` in `src/sortyard/__init__.py`). |
| `src/sortyard/services/` | The five §4 services and the other entry points (table above). |
| `src/sortyard/auth/` | Authentication of people (SY-DEC-028 (1)). `ports.py` is the `AuthProvider` port: `complete` answers a verified `Assertion` (principal keyed by issuer and subject, `SecondFactor`, issued and expiry times) or raises `AuthRefused(reason)`. `token.py` is the built-in token-verifying adapter (entry point `token` in group `sortyard.auth_providers`; settings `SORTYARD_AUTH_TOKEN_*`): a bearer JWT verified by `jws.py` (asymmetric algorithms only, on `cryptography`) against the issuer's JWKS, fetched again on an unknown `kid` (rotation), with issuer, audience, algorithm allow-list, expiry and a required second-factor claim mapping; `firebase()` configures Firebase ID tokens (`firebase.sign_in_second_factor`; session cookies refused; trusted tenants, the tenant folded into the principal's issuer as `<issuer>#<tenant>`) (`tests/test_auth_token_adapter.py`). The port's discovery and the generic OIDC adapter are build entry 1 (`sy-auth-adapter-boundary`). |
| `src/sortyard/secrets/` | Credential custody (owner intents I96, I98, I106). `slots.py` fixes the four kinds (byos/claude, byos/codex, byok/anthropic, byok/openai) and the files each consumer mounts; a kind holds any number of named credentials, addressed as the slot `<kind>/<name>` (name: 1-40 lower-case letters, digits, inner dashes), and `default_name` is the one a one-credential read takes (the only one, else `default`, else the first by name; choosing among several is a later change). `store.py` is the `CredentialStore` port: `put(slot, files, revision=None)` (add or rotate; a named `revision`, a sign-in's flow id, is the label `revision.sortyard.io/<name>` and `describe`/`list` report it until the next write), `remove(slot)`, `describe(slot)` and `list(kind)` → `{set, keys, updated_at, status}` (never a value; `put` answers the same from its own write), and `read(slot)` (a bare kind reads its default), which only kernel-side code (the Codex keeper) may call: the API never does. `kubernetes.py` is the default store: one Secret per kind, `sortyard-credential-<kind with / as ->`, in the worker namespace (`SORTYARD_JOBS_NAMESPACE`), a credential's files under `<name>.<file>` and its write stamp as the label `updated-at.sortyard.io/<name>`; it only gets (metadata only, except `read`) and merge-patches (no create, delete, apply or annotation, so no last-applied copy of a value), and a patch asks for metadata back, so the API never receives a value. The chart makes the four Secrets (ordinary, Opaque, no `data`, `helm.sh/resource-policy: keep`) and gives the API a service account and a Role on exactly those names (get, update, patch), when the workers run in the release's cluster and the store is kubernetes, with the kernel on or `kubernetes` named explicitly; the kernel gets the same `SORTYARD_CREDENTIAL_STORE` and `SORTYARD_JOBS_NAMESPACE`, so a kernel-side read opens the store the API writes. Merge patch rather than get-and-replace because named credentials of a kind share one Secret (I106) and a replace would need sibling values the API may not read. Another store plugs in through the `sortyard.credential_stores` entry point named by `SORTYARD_CREDENTIAL_STORE` (`kernel.credentialStore`, default `kubernetes`); `sortyard-api` refuses to start (exit 2) on an unknown name. Tests: `tests/test_secret_store.py` on `tests/fake_jobs.py`. `capacity.py` holds which credentials are out of capacity (`sortyard.credential_capacity`, migration 0014; SY-DEC-031): a mark is bound to the write it describes, so a rotation ends it. `sortyard.services.credential_pool` is the kernel's pool of them: worker Jobs of a template that names credential kinds run on the first usable one by `secretKeyRef` (no lane secret of the same purpose alongside), and a `capacity` outcome runs the same dispatch again at once on the next one (Job `<job>-f<n>`, the same stay); the item waits only when all are out. A byos/claude credential holding only the retired login file (`slots.RETIRED`; the store's `read` raises `RetiredCredential`) is never chosen, and when all are such the choice is as if none is stored: the pool reads byos/claude credentials for that, the only Secret data a launch reads, and a failed read raises (as a failed list does) rather than keep the credential; a retired file counts even when empty. Marks are bound to the write by the store's `generation.sortyard.io/<name>` label. |
| `src/sortyard/auth/` | Extensible authentication, build entry 1 of [SY-DEC-028](DECISIONS.md) (1). `ports.py` is the `AuthProvider` port (`capabilities`, `begin(redirect_uri, state) -> AuthRequest`, `complete(Callback | bearer) -> Assertion`) and its types: `Assertion` (`Principal` keyed by issuer and subject, `SecondFactor`, issued/expires), `AuthRefused(code, reason)`, `AuthConfigError`, `NotInteractive`. `discovery.py` selects the adapter by `SORTYARD_AUTH_PROVIDER` among the `sortyard.auth_providers` entry points (default `oidc`; its factory gets `environ=`); `open_provider` refuses an unknown name and an adapter that cannot assert a second factor. `session.py` is core's own gate (`require_capable`, `accept`, `sign_in`): no session without an asserted second factor, whatever the adapter, except under the deployer's explicit `accept_without_second_factor` in the evidence rule (I114), which the session records (`principal_session.second_factor_asserted`/`second_factor_waiver`, migration 0019). `evidence.py` holds the per-issuer second-factor evidence rules (`amr_mfa`, `amr_factor_kinds`, `acr` allow-list, a named `claim`; `provider: entra` adds its Temporary Access Pass refusal); none is a default, so an adapter without one refuses to start. `jws.py` verifies RS256/384/512 against a JWKS on the standard library (no JOSE SDK; `alg: none` and HMAC refused). `oidc.py` is the generic OIDC adapter (discovery, code flow with PKCE S256, ID-token checks: signature, issuer, audience/azp, expiry, nonce; a JWKS fetched again once on an unknown `kid`), configured by `SORTYARD_AUTH_OIDC_*`, stateless between `begin` and `complete` (the caller keeps the `AuthRequest` server side). `fake.py` is a strict fake for tests, not an entry point. Not wired into the API yet (API cutover: build entry 8). Tests: `tests/test_auth_adapter.py` against the local issuer `tests/oidc_issuer.py`; `tests/test_auth_boundary.py` refuses any provider SDK import under `src/sortyard`. |
| `src/sortyard/principals.py` | Principals, acting identities and workspaces, build entry 3 of [SY-DEC-028](DECISIONS.md) (2) (migration `0017_principals.sql`: `principal`, `workspace_member`, `acting_identity`, `workspace_invite`, `principal_session`). `can(principal, identity, action, resource)` is the one authorization function: workspace roles (`owner`, `admin`, `member`, `viewer`) bind to the principal, an acting identity's rights only narrow (`effective_rights` = principal's ∩ identity's, computed at each check), and the (2).4 table's invite, role-change and removal rules, last-owner protection and project scope are its. The store operations ask it before writing and leave an AuditLog entry and a ledger Event each: `create_invite`/`accept_invite` (single use, expiring by the wall clock, redeemed only in its own workspace, re-checked against the inviter at redemption, a second factor required through `sortyard.auth.session.accept`), `change_role`, `remove_member` (revokes the member's sessions and identities in the workspace), `create_identity` (a wider set refused, never clipped), `revoke_identity`, `start_session`/`authenticate_session` (the role read at each check). Each operation is one transaction (its own on an autocommit connection, a savepoint inside the caller's) and locks the membership and acting-identity rows it authorizes by until it ends. Its API operations are in `spec/openapi.json`, marked design: no route serves them until the API cutover (build entry 8); `acceptInvite`'s first-time invitee, who holds no RoleBinding, authenticates with its own scheme (`inviteeAssertion`: a second-factor sign-in assertion, with the code as the other credential). Test: `tests/test_principals.py`. |
| `src/sortyard/kernel/item.py` rules | From rules level 9 (SY-DEC-040, amended 2026-12-06) the item workflow reads every path rule from the table: `Rules`/`rules_of` give, per table, the review states and the finding kinds that block a verify round, the probe states, the states whose call carries the rounds (`[history]`), the progress states and the outcomes whose head may not come back, the states that give the slot back (the record payload's `releases`, which `src/sortyard/lane/runtime.py` frees the slot on), and the decision state's `not-by-table` and `always-person`. Up to level 8 `rules_of` returns the rules the code held, by version, so running items replay unchanged. The shipped table is level 9; `tests/item_states_v8.toml` is version 8; `tests/test_rules_in_table.py` holds the two equal. The highest level the registry adopts is the deployment setting `SORTYARD_ADOPT_LEVEL` (chart `definitions.adoptLevel`, `sortyard.definitions.adoptable`); stored tables are admitted from at every level read (`READ`). A level 9 review call carries the table's blocking kinds, which the brief names and the entry point packs a verify report by. What still lives in code, and why, is listed in DECISIONS.md SY-DEC-040. |
| `src/sortyard/kernel/item_states.toml` | The shipped item state table, the one-pass workflow (SY-DEC-043, I118; the default since sy-change-one-pass-default; the table before it, with verify rounds, is `tests/item_states_verify.toml`, which the workflow tests run on): merging only the commit the last review saw, or it with base merges alone on top (else `unreviewed`: a review of the diff since; SY-DEC-043 amendment T2), which under rule fix-diff-review only checks the fix answers the findings sent to it and never starts a second fix round (`unanswered-after-fix`: a person decides; `worker.fix_diff_bounded`, `tests/test_fix_diff_review.py`), build, its evidence the pull request's CI (owner intent I123: the worker runs no proof of its own; T1's proof container and `unproven` are gone, and a lane file's `proof` key loads and is ignored), one full review, one fix round answering every finding (`replied`, `unresolved`), `fixing-checks` before the review, `checking-after-fix` green to merging. A level 9 owner call names the outcomes its state takes (`outcomes`); the launcher briefs a build or fix in four steps (`BUILD_STEPS`, `FIX_STEPS`: build or fix, test here, a user-flow acceptance test CI runs, which fails on the base, commit), and answers (`ANSWER_RULE`) only when they are taken, and `sortyard.services.worker` reads them (`_built`, `_fixed_result`). `tests/test_one_pass.py`. |
| `src/sortyard/definitions.py` | The definition registry, first slice entry 1 of [SY-DEC-040](DECISIONS.md) (owner intent I112): the item state table (`state-table`) and the decision policy (`decision-policy`) as immutable versions in `sortyard.workflow` (migration 0020 on the 0001 table; document `spec/workflow.schema.json`, id `<kind>/workspace/<workspace>` or `<kind>/project/<project>`, version `1`, `2`, ...), in workspace or project scope. `check` reports every broken rule (the loader's first, then the slice's own: the rules level the running workflow interprets, checking, reviewing and fixing kept with their owners, checking's limit a duration, every owner one the image table names); `adopt` writes a version with its audit entry and ledger Event in the caller's transaction, or nothing (the same text as the scope's latest adopts nothing); `resolve` gives a project's latest version, else the workspace's, else the image's file byte for byte (`default`). Test: `tests/test_definitions_store.py`. Its API is `src/sortyard/api/definitions.py` (entry 2): `getEffectiveDefinition`, `getDefaultDefinition`, `listDefinitionVersions`, `getDefinitionVersion` (viewers; `project_id` query names a project's scope, absent the workspace's), `checkDefinition` and `adoptDefinitionVersion` (admin, operator; a project-confined token adopts for its own project only, never the workspace's; a refusal is 422 `definition` with `errors`); the image's default has no write. They replace the design-only `/workflows` operations. Pinning (entry 3, migration 0021): `admitItem` resolves the item's project's state table and decision policy (`handlers.admit`), starts the workflow on that table (through the lane's check-limit; `Kernel.start_item` takes the table) and writes on `item_spec` which definitions it runs under (`definitions`, shown by getItem and getItemTimeline), its table's `merged_states` (what the scheduler, the queue and admission read to clear a link on it, for the blocker's own table) and the policy's rules (`decision_policy`: an adopted one, else the deployment's default, the chart's `kernel.decisionPolicy` which the API mounts too, else the image's; the decision step in `src/sortyard/lane/runtime.py` answers from it, and from the deployment's policy for an item admitted before pins). What a new item was resolved to is committed in `sortyard.item_pin` before its workflow is started, on a connection of its own (`Kernel.connect`), so a retry after a lost start pins what the workflow runs on; an identical retry is answered before any definition check, and a stored version that no longer passes today's checks refuses admission. Test: `tests/test_definitions_pinning.py`. Test: `tests/test_definitions_api.py`. |
| `src/sortyard/api/` | The API service's REST surface (§4, §7). `permissions.py` is the §7 permission matrix in code (`OPERATIONS`, held to the spec's `x-sortyard-roles` by `tests/test_api_contract.py`). `auth.py` holds bearer tokens: service-account issuance (refusing any token set that could both create and claim tasks) and operator tokens. A binding scoped to a project that names none, and a disabled operator, get no token, and a token of either is refused on every request (`tests/test_api_auth.py`). `routing.py` routes, authenticates and authorizes before any read. `handlers.py` has one function per operation, the backlog's among them (entries written, ranked and read before admission, in `sortyard.backlog_entry`, migration `0006_backlog_entries.sql`; SY-DEC-021). `store.py` is the Postgres access, with the AuditLog and ledger writes every mutation makes. `amendItem` (POST `/items/{item_id}/inputs`; admin, operator) amends a queued item in place (SY-DEC-040 I117 amendment, P5): its `spec`, `scope`, `blocked_by` and `priority`, only while the item is in a queue state (or has none) and holds no lane slot, else 409 `in_work` (an amendment in flight is a decision answer, `requestItemChange`). Each amendment is a new input version in `sortyard.item_input` (migration `0022_item_inputs.sql`, append-only, version 2 on; `item_spec` stays version 1, written once), the item's links are rewritten under the `item_link:<workspace>` lock with a cycle refused naming it (422 `cycle`), and the item's timeline gets an `amend` Event with the actor, the reason and each changed input's previous value. The worker's spec (`sortyard.kernel.store.Items.spec`) and getItem read the latest version (`latest_input`; before 0022, as admitted: `inputs_ready`). Admitting the same id again is still compared with what it was admitted with. Test: `tests/test_queued_amend.py`. `credentials.py` is the workspace's model credentials, write-only (I96, I106): `listCredentials` (each kind's file names and its set named credentials, with updated_at, updated_by from the audit log, and status; never a value), `setCredential` (PUT `/credentials/{source}/{provider}/{name}` with `{files}`: adds, 201, or rotates, 200; admin's alone) and `removeCredential` (204; admin's, or an operator's for a `byos` subscription only, SY-DEC-033), both refused to a project-confined token; a value goes to the `sortyard.secrets` store only (the audit entry names slot, keys and actor), a body over 64 KiB is refused unread (413), and a store that cannot be opened answers 503. The store is the installation's, so the operations answer only in its credential workspace (`SORTYARD_CREDENTIAL_WORKSPACE`, chart `kernel.credentialWorkspace`; unset: every credential operation answers 503, reason `credential_workspace`), and 404 elsewhere. A write to a slot holds a transaction-scoped advisory lock from before its existence check, so 201/200 and the audit follow write order; the store's `put` answers the metadata the response needs, so no store call follows the write. `status` is what a keeper reported (the store's `status.sortyard.io/<name>` label), else null (`tests/test_api_credentials.py`). `subscriptions.py` is Settings > Subscriptions' API (owner intents I96, I106; every sign-in operation, and the pending sign-ins in the list, a workspace-wide admin's or operator's, SY-DEC-033): `listSubscriptions` (each byos credential's state, from the store's metadata and `sortyard.credential_status`, whose row is bound to the store write it describes by its `revision`, the sign-in's flow id; never a value) and the Codex sign-in by device code (`startCodexSignIn`, `pollCodexSignIn`, `cancelCodexSignIn`; flows in `sortyard.sign_in_flow`, migration `0012_subscription_sign_in.sql`), which writes the Codex CLI's auth file to `byos/codex/<name>` with the flow id as the write's revision (a poll that wrote it but failed before its records committed is finished by the next one, without the issuer) and answers no token, and the Claude Code sign-in (`startClaudeSignIn`, `pollClaudeSignIn`, `submitClaudeSignIn`, `cancelClaudeSignIn`; migration `0013_claude_sign_in.sql`): the API records the flow and talks to the sign-in Job only through the channel Secret `sortyard-sign-in-claude` (metadata reads, a write-only code; `CredentialAccess.claude`, the `ClaudeChannel` port), the kernel service starts and stops the Job (`src/sortyard/services/sign_in_launcher.py`; the API holds no Job rights), and the Job (`sortyard-worker sign-in claude`, `src/sortyard/services/claude_signin.py`) runs `claude setup-token` under a pseudo-terminal and writes the token to `byos/claude/<name>` itself; every channel write is conditional on its flow, state and version (`claude_signin.swap`), a poll completes from the store's revision first, and failure reasons are fixed texts (`tests/test_claude_signin.py`, with `tests/fake_claude_cli.py`). It reaches the store as `credentials.py` does (`credential_access`, `open_store`: the same credential workspace, 503 and 404), and the Codex issuer through `CredentialAccess.codex`, the `CodexIssuer` port in `subscription_ports.py`, served by `src/sortyard/services/codex_auth.py` over HTTP (`SORTYARD_CODEX_ISSUER`) and by `tests/fake_codex.py` in tests (`tests/test_codex_signin.py`). `bootstrap.py` is `sortyard-api --bootstrap FILE`: a deployment's workspace, projects, operators and role bindings from one TOML declaration, through `handlers.validate`, in one transaction; it creates what is missing and refuses, without overwriting, what exists with different content (`tests/test_bootstrap.py`; README, "First operator"). |
| `src/sortyard/engine/` | The durable workflow engine boundary (HARNESS-V3 §3.1): start a workflow, a durable timer, a signal from outside, a retried and recorded step. The **only** package that imports the engine SDK (Temporal; `tests/test_engine_boundary.py` holds this). `testing.py` starts a real engine server for tests. Why Temporal, the versions and the failure-test results: `docs/decisions/workflow-engine.md`. |
| `src/sortyard/kernel/` | The workflow kernel (HARNESS-V3 §3.1). `item_states.toml` is the item state table: every state names its owner, limit, default and reason, and adding a state is a change to that file only. `states.py` loads it and refuses a state that could stall (a missing field, a blocked state, no exit). `item.py` is the one generic workflow that runs the table on `sortyard.engine`: it records each transition, calls the owner step, starts the limit as a durable timer and applies the declared default when the limit passes; a decision always answers in the same pass. Nothing an owner or a signal sends can stop an item: what is not understood counts as no reply, and the limit still applies. An item ends in one of two terminal states: `merged`, or `withdrawn` (SY-V3-ITEM-WITHDRAW), which is reached only as the decision's answer `withdraw` and never carries the merged lifecycle kind. |
| `src/sortyard/kernel/ledger.py` | The kernel's projection in Postgres (HARNESS-V3 §3.2; migration `0003_kernel_items.sql`): items, runs and links, each row carrying the tenant (`workspace_id`), beside the event ledger. `Ledger.record` is the item workflow's record step: one database call writes the item row, its run rows and one ledger Event together. `Ledger.escalate` appends an escalation Event about an item without changing its state, once per transition. `queue` and `timeline` are two of the tracker view's reads (`getProjectQueue`, `getItemTimeline`; `getItem`, one item with its spec, lane, repository, links and state, and `listItems`, every item of a project with its state, state kind and lane, ended ones included and filtered by state kind, are read in `src/sortyard/api/handlers.py`). An item blocked by a withdrawn item stays in the queue, with that blocker named in `ended_blockers`. Nothing writes item state any other way: the database refuses a direct update, and `requestItemChange` sends the workflow a signal instead. |
| `src/sortyard/kernel/preflight.py` | Capabilities and preflight. `capabilities.py` loads a lane capability file (HARNESS-V3 §3.3; format shown by `lane_example.toml`): worker and CI image by digest (or, with `ci = "checks"`, no CI image: the lane's CI is the checks its repositories name, on its runner pool), repositories, secrets, services, runner pool and the resolver of a failed need. It refuses a worker image digest that differs from the CI image digest, a CI image beside `ci = "checks"`, a secret marked optional, and a task need the lane does not declare. `preflight.py` is the `capability-checker` and `need` owners (`Preflight`): one probe per need through the `Probe` interface, each result recorded; a failed probe dispatches no build, opens or joins the one open capability-gap item for that need (`GapRegistry`), and `close_gap` sends every linked item back to preflight. Real probes (GitHub, secret store, cluster) are adapters outside the kernel. |
| `src/sortyard/kernel/admission.py`, `scheduler.py`, `observer.py`, `store.py`, `policy.py` | The lane runtime's kernel side (SY-V3-LANE-RUNTIME; migration `0004_lane_runtime.sql`). `admission.py` checks an item (outcome, a named acceptance test, lane, declared needs, resolving links, risk tier) and writes the item, its links and its spec, or nothing; the API's `admitItem` calls it and starts the workflow in the same transaction. `scheduler.py` is the owner of `admitted`: an item is dispatched when its blockers are merged and its lane (`slots` in the capability file) has a free slot, the grant being a row written under a lane lock; among dispatchable items the one most others wait on goes first (held count, transitive over blocked_by links, `asks.HELD`; SY-DEC-040 P4), then admission order; only the first of them is dispatched, whatever slots are free, and nothing is granted ahead of its ask. `asks.py` is the open asks (`listProjectAsks`): items in a person-owned state, items in a model-capacity wait escalated to the operator, and ended items whose Job cleanup was refused (those two open when escalated), each naming who is asked (operator, then admin as well after `REROUTE`, 2h; SY-DEC-028) with `held` and `held_ids` (the items of its project that wait on it, through links in any project), ranked by `held`; `Ledger.escalate` writes `asked`, `held` and `held_ids` into every escalation Event's facts. Test: `tests/test_held_first.py`; the slot is free again when the item ends, merged or withdrawn. `store.py` reads specs and the open stays (dispatch number, action, detail on `item_run`) and is the Postgres `GapRegistry` and probe-result sink; `JobLogs` keeps each dispatch's worker Job log (migration `0026_job_log.sql`: `sortyard.job_log` per dispatch, its lines in `sortyard.job_log_line`, a cursor per Job and container in `sortyard.job_log_cursor` written with the lines; past `LOG_CAP`, 2 MiB, one marker line ends it), which getItemLog reads (`read_log`) and getItem's `stop.log` links to. `observer.py` is the polling loop: each pass asks every open stay's owner for an outcome and sends it with the stay's dispatch number; it holds no state. `policy.py` loads the decision policy that the decision step consults (`decision_policy.toml`, shipped with two rules: a `withdraw` request sent with the role operator is answered `withdraw`, and a `recheck` request sent with the role operator is answered `recheck`, which leads to `checking` (SY-V3-RED-FIXED-ON-BASE); a policy file that replaces it must carry those rules itself). Admission refuses an id that was withdrawn. |
| `src/sortyard/lane/runtime.py` | Puts a lane together (`build`): every owner of the shipped table on one database, GitHub port and jobs port, the looks the observer uses, and opening an item's pull request once its build is observed. A pull request the ci-adapter or the merge-adapter finds closed unmerged is opened again in that pass, once per branch (their owner calls and looks both go through `reopened`; `find_pull` counts the branch's pull requests closed unmerged in the list it already reads); closed again after that, the state answers with the finding "pull request closed unmerged again", and when GitHub refuses with a 422 (its branch is gone, say) with GitHub's refusal as the finding (`red` in checking, `conflict` in merging) instead of waiting out its limit (SY-V3-CLOSED-PULL). Its record step also cleans up after an item that ends without merging: it records the transition with what the item left (`left_open`: its branch, and its pull request open, merged with its commit, closed, none, or not read), in the item row and in the ledger Event, then deletes the item's Jobs and per-job secrets (before recording, when GitHub was not read, so that a retry reads again; after `UNREAD_FIRST_AFTER` it records "not read" first, so the item ends and frees its lane slot); the engine retries the step (one second, doubling to 100) until it succeeds, or until a delete is still refused `CLEANUP_ESCALATE_AFTER` (900 seconds) after the item ended: then `Ledger.escalate` appends one escalation Event to the item's timeline (transition `escalation`, facts `job_cleanup_refused`, the last error, and `jobs`, the item's Job label) and the step stops, leaving the Jobs to whoever answers it (SY-V3-CLEANUP-ESCALATES). |
| `src/sortyard/lane/` | Lane adapters: the ports a lane's work runs on (HARNESS-V3 §3.1, §3.3). `github.py` is the GitHub port (`GitHub`, a Protocol; `HttpGitHub`, the real client as a GitHub App; the kernel runs `sortyard.services.check_output.CheckOutput`, the same client plus `failed_output`, which puts the failed checks' output (bounded, marked as data) in a red verdict for the fix brief; a client without it, `HttpGitHub` alone, gives a red verdict whose output says it was not read) and what runs on it: `CiAdapter` (owner `ci-adapter` of `checking`), `MergeAdapter` (owner `merge-adapter` of `merging`) and `RepositoryProbe` (the preflight probe of a `repository` need). There is no webhook receiver: an owner answers at once when GitHub already knows, else leaves the stay open, and `observe` is the same look for a poller. Checking writes one thing: a red head's branch is updated from its base (`update-branch`) and the stay waits for the new head's checks; GitHub refusing (422: nothing to update, a conflict) answers red, so a check whose cause is already fixed on the base runs again rather than going to a fix (SY-V3-RED-FIXED-ON-BASE). Merging never waits on what cannot clear by itself: a branch behind its base is updated at once, merges of the base on top of the reviewed commit need no new review, any other new commit answers `moved` (back to `checking`), and what only a change to the pull request can clear answers `conflict` with a stable finding. The pull request of an item is found by its branch, `sortyard/<item id>` (`branch_of`, which the worker launcher uses too); `permissions_for` is the one rule for when a token asks for the workflows permission. Tests run the real client against `tests/fake_github.py` over HTTP; the fake and the client are held to GitHub's published API description, vendored in `tests/contracts/github/` (`tests/test_github_contract.py`). |
| `src/sortyard/lane/jobs.py`, `src/sortyard/lane/worker.py` | The worker launcher. `jobs.py` is the jobs port (`Jobs`) and its Kubernetes client on the standard library (`KubeJobs`): launch a Job with its brief (a ConfigMap) and its per-job secret, read its phase and termination message, refresh the secret's token (keeping the tokens it replaced), read the tokens a Job's own per-job secret holds, delete a Job with what it created, and list and delete an item's earlier dispatches by label. `worker.py` is the `executor` and `reviewer` owners (`Launcher`): one Job per dispatch under a name derived from tenant, item and dispatch, so a repeated call launches none and nothing is kept in memory; a launch first revokes at GitHub (`GitHub.revoke`, DELETE /installation/token) every token the item's earlier Jobs' secrets hold, then deletes those Jobs, so a pod of an earlier stay is refused when it pushes (one writer per stay, plan item X2; a revocation answered 401/404 is done, any other failure fails the launch and nothing is made); the Job's deadline is the stay's limit (`limit_seconds` of the owner call, in the brief too), and the agent is given `PUSH_MARGIN` seconds fewer (`agent_seconds`: the brief's `agent_seconds` and the agent container's `SORTYARD_LIMIT_SECONDS`), so a build stopped at its limit is pushed before the deadline (SY-DEC-037). `Launcher.observe` turns a finished Job into the state's outcome, replaces an ageing token while the Job runs, never for a Job whose stay is closed (`Items.stay_open`), and revokes the tokens and deletes the per-job secret when it ends; `probes` gives the preflight its `secret`, `service` and `worker-image` probes. The fake Kubernetes API server for tests is `tests/fake_jobs.py`, held to the OpenAPI fragment in `tests/contracts/kubernetes/`. |
| `src/sortyard/lane/joblog.py` | The log collector (owner intent I123, the job-log addendum): a loop of the kernel service beside the observer, never in its way (`Runtime.collector`; its pods read with a request timeout of their own, `LOG_TIMEOUT`, and a time budget per pass). Each pass opens a log for every open build, fix or review stay, and reads on every log not ended: each Job of the dispatch (failovers `<job>-fN` included), each container, from its cursor (`Jobs.logs`, the pod log read with `sinceSeconds` and a read cap far past the store's). What is new is masked as a block with the one redaction (handed in as `mask`, `sortyard.redaction.masked`), a credential that spans lines masked as one record; lines that may start one not printed whole yet, and a line not ended, are held back unkept (bounded) and read again next pass, so no state is kept in memory. A log ends once its stay has closed and each Job was read to its end after it ended, or `incomplete` when a Job or pod was gone first; a failed read ends nothing. Tests: `tests/test_job_log.py`. |
| `src/sortyard/lane/traces.py`, `src/sortyard/kernel/trace_ids.py`, `src/sortyard/telemetry.py` | Each item's trace (owner intent I123, the traces addendum), sent once the item has ended; nothing runs in the item workflow or its record step. The launcher keeps each worker Job attempt (a failover `-fN` is its own) in `sortyard.trace_job` (migration `0027_traces.sql`): `JobTraces.started` as it creates the Job (mode, provider, model, effort, limit and agent seconds), `JobTraces.ended` the first time `Launcher.observe` sees it ended, before a failover or cleanup deletes it (`job_end`: the outcome read off the worker's own result, typed `timed-out` for an agent stopped at its limit or a Job at its Kubernetes deadline; findings raised and answered; the result's `stats`). `TraceExporter`, a loop of the kernel service (and a last pass as it stops), sends each ended item once (`sortyard.trace_sent`): the root span `sortyard.item`, a span per stay from the run rows and their Events, a span per Job attempt under its dispatch's stay; every span says whether the item merged; a Job never seen to end ends `timed-out`, `withdrawn` or `interrupted`. `src/sortyard/kernel/trace_ids.py` derives every id, stdlib only (the trace from workspace and item, the first 16 bytes of a SHA-256: getItem's and getItemLog's `trace_id`, kept on each `sortyard.job_log` row; a span from the item and a stay's sequence or a Job's dispatch and attempt: the brief's `trace`, which the worker prints as its first log line) and holds `STATS`, the worker result's optional `stats` contract (the worker adds its own measured duration and given seconds). `src/sortyard/telemetry.py` (outside the kernel, handed in as `traces.Spans`) sends finished spans over OTLP/HTTP JSON on the standard library from a bounded outbox on a daemon thread (`OTEL_EXPORTER_OTLP_ENDPOINT` + `/v1/traces`, chart `observability.otlpEndpoint`; unset: nothing is kept or sent); an attribute is a name, a number or a flag, never text the redaction would mask. Test: `tests/test_traces.py`, the runtime harness with the strict fake collector `tests/fake_otlp.py`, held to the opentelemetry-proto files vendored in `tests/contracts/otlp/`. |
| `src/sortyard/report/` | Reports read from the kernel's ledger; nothing in it writes. Not kernel, so not counted by SY-DEC-010. `exit_report.py` is `sortyard-exit-report` (table above). |
| `src/sortyard/console/` | Console views (owner intent I96): `views.py` holds the rules a view spec keeps (`{route, a2ui, bindings}`: A2UI v1.0 createSurface and updateComponents messages, checked against A2UI's v1.0 message schema vendored under `spec/a2ui/v1_0` with its source commit and against `spec/console-catalog.schema.json`; every binding a GET operation of `permissions.OPERATIONS` a viewer may call, with only that operation's parameters). The installed API reads the schemas from the packaged `schemas.json`, which `python -m sortyard.console.views` rewrites from `spec/` (the tests fail when it drifts). `views/*.json` are the built-in views; `listViews` and `getView` (`src/sortyard/api/views.py`) serve them (`builtin: true`) with the workspace's stored views (`sortyard.console_view`, history in the append-only `sortyard.console_view_version`, migration `0007_console_views.sql`). A built-in file that breaks the rules fails `tests/test_api_views.py`, never a request. And the console's built bundle (SY-DEC-023, SY-DEC-030): `static/` (index.html, hashed assets with `.gz` siblings) and `MANIFEST.json`, written by `npm run build` in `console/`. A build output: gitignored, never committed or edited by hand; ci.yml's test job and the Dockerfile's `console` stage build it, and the image ships it as package data. Without it the API answers `/console/` 503 `console_not_built`. Tests: `tests/test_console_bundle.py` (skips unbuilt; fails under `SORTYARD_REQUIRE_CONSOLE=1`, as in CI), `tests/test_console_static.py`. |
| `console/` | The console source: Vite, React 19, TypeScript, Tailwind 4, Vitest, exact versions in `package-lock.json`. `npm run build` rebuilds the bundle. The view runtime is `console/src/views/`: the console route `/console/v/<view_id>/<route params>` (or a view's own route, `/console/board`) loads the view with getView, refuses it client-side when a component is outside the catalog (`runtime.ts` `viewErrors`, the same registry the renderer uses), then reads each binding's GET operation with the session token and route parameters into the surface's data model, every `refresh_seconds` (minimum 5) while the page is visible; a failed binding shows its error, the others render. Operation paths come from `console/src/views/get-operations.json`, the viewer GETs of `sortyard.api.permissions.OPERATIONS` (the registry the server's view validator holds bindings to), written by `python console/scripts/operations.py` (`tests/test_console_view_operations.py` fails when it drifts). The navigation lists listViews. Settings › Workflows (`console/src/settings/Workflows.tsx`, SY-DEC-040 entry 4) shows the workspace's or a project's state table and decision policy, where each comes from (project, workspace or default), the scope's versions with their author and reason, and an editor that runs checkDefinition before adoptDefinitionVersion (a text with a broken rule is never sent); test `console/src/settings/workflows.test.tsx`. |
| `src/sortyard/models/` | The §3 domain models. `_generated.py` is generated by `codegen.py` from `spec/*.schema.json`; **never edit it by hand**. `_runtime.py` is the base `Model` (`from_dict`/`to_dict`). |
| `spec/` | The frozen contract: one JSON Schema per §3 object, plus `spec/openapi.json`. Their tests are `spec/test_schemas.py` and `spec/test_openapi.py`. Conventions are in `spec/NOTES.md`; the §7 permission matrix, summarised, is `spec/PERMISSIONS.md`. |
| `charts/sortyard/` | The Helm chart. It has **one** values file, `charts/sortyard/values.yaml`. Templates: API, Postgres (StatefulSet + Secret), the migration Job, and with `engine.enabled=true` the workflow engine server on Postgres (`charts/sortyard/templates/engine.yaml`: Deployment, Service and a schema Job running `charts/sortyard/engine/setup.sh`). `replica/engine_server.py` runs that rendered server with docker for `tests/test_engine_server.py` (the four failure tests against the server on Postgres; skipped unless `SORTYARD_ENGINE_SERVER_TARGET` is set, required in `slow.yml`). With `kernel.enabled=true` (which needs the engine) `charts/sortyard/templates/kernel.yaml` adds the kernel service: one Deployment (one replica; its init container runs `charts/sortyard/kernel/wait_engine.py` until the engine answers), its ServiceAccount, two ConfigMaps of files rendered from values (the lane capability files, which the API mounts too, and the worker configuration and decision policy), and a Role and RoleBinding in the worker namespace that grant exactly what the jobs port calls (`tests/test_chart.py` runs the port against the fake API server and compares). With `kernel.workers.sameCluster=false` the worker Jobs run in another cluster, reached through a Secret (`server`, `token`, `ca.crt`), and no Role is rendered. With `redMain.enabled=true` (which needs the kernel) `charts/sortyard/templates/red-main.yaml` adds the red-main observer: one Deployment with no service-account token and its watch file. Every credential is a required Secret reference: the render fails without it. With `image.digest` set (`sha256:` plus 64 hex characters, or the render fails) every Sortyard container is named `repository@sha256:...` and no tag is rendered. |
| `charts/sortyard/migrations/` | Numbered SQL migrations plus `migrate.sh`, their runner (the Job's command, and what the tests run). |
| `replica/` | The one-command local replica (see [Local replica](#local-replica)): `replica/replica.sh`, the kind config, replica values, and the fake outside provider in `replica/fakes/` (GitHub's API and git hosting: `replica/fakes/fake_github_host.py`, `replica/fake-github.yaml`). For the kernel: the lane capability file `replica/lane.toml`, the worker image `replica/worker/` (the Sortyard image plus a scripted agent) `replica/bootstrap.toml`, the declaration `sortyard-api --bootstrap` makes the replica's workspace, project and operator from, `replica/admit.py`, which gets a token for the declared binding and admits an item through the API from inside the API pod, and `replica/read.py`, which reads one API path the same way (the smoke test's operator read, and each merged item as the API reports it). |
| `scripts/` | Scripts CI runs. `scripts/ci/new_tests_fail_on_base.py` is the I123 guard ci.yml's test job runs on a pull request (the base commit's copy): a change to shipped code adds or changes a test file, and at least one must fail when run against the base commit (its acceptance test); other test files the change adapted may pass there, and any file that gives no verdict (collects nothing, a usage error, a timeout) fails the check. Tests: `tests/test_new_tests_fail_on_base.py`, `tests/test_ci.py`. |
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

Database tests (`tests/test_migrations.py`, `tests/test_bootstrap.py` and others marked `requires_postgres`) are skipped unless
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
3. deploys the **fake outside provider**, **GitHub**, from `replica/fake-github.yaml`: `replica/fakes/fake_github_host.py` serves
   GitHub's REST API with the tests' strict fake (`tests/fake_github.py`) and git over HTTP
   on a bare repository, behind a GitHub App key Secret made for the cluster;
4. installs **`charts/sortyard` itself**, with `replica/values.yaml` layered on top. That file
   only enables the engine and the kernel (pointed at the fake GitHub, with the scripted agent's commands) and shrinks the volume. Topology, Services,
   Secrets and the kernel's Role are the chart's own;
5. smoke-tests the result: `/healthz`, `/readyz` and `/v1/info` through the API Service;
   migrations recorded; the engine answers the API pod; the kernel is rolled out with its
   replica available; and an operator made by `sortyard-api --bootstrap` (from
   `replica/bootstrap.toml`) reads through the API's own door (`replica/read.py`);
6. runs the **lane**: makes the workspace, project and operator with `sortyard-api --bootstrap`
   (from `replica/bootstrap.toml`), admits an item through the API and waits until it is merged, in Sortyard
   and as a pull request on the fake GitHub of the commit a real worker Job pushed; then admits
   a second item, deletes the kernel pod while its build Job runs, and waits until that one is
   merged too. Each item is also read through the API, which must report it merged.

Other commands:

```sh
./replica/replica.sh smoke     # re-run the smoke test
./replica/replica.sh lane      # run the lane again: two more items, one kernel pod deleted
./replica/replica.sh forward   # API on http://localhost:8080 (foreground: use a second terminal)
./replica/replica.sh logs api  # follow a component (default: kernel)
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
object store), add a fake for it under `replica/fakes/` and a manifest that deploys it, as
`replica/fake-github.yaml` does for GitHub. Never stub out Sortyard's own components.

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
- People sign in to the console through the auth adapter (`src/sortyard/api/signin.py`,
  chart `kernel.auth`; README "Signing in to the console"), and the API takes their session
  cookie, but human operator tokens are still accepted everywhere until the session cutover
  (SY-DEC-028 build entry 8), and operator tokens carry no `--on-behalf-of` attribution yet.
  The way a deployment gets its first operator (`sortyard-api --bootstrap`) is interim too.
- The replica runs with browser sign-in off: it has no fake identity provider (the OIDC
  adapter needs an https issuer, which a fake in the replica would have to serve with its own
  certificate). The full flow is tested in process against a real-HTTP local issuer
  (`tests/test_browser_sign_in.py`), not on a deployed origin. The bootstrap creates and never changes or removes: an object
  that differs from the file is refused, and is changed through the API.
- The chart deploys the API, the engine server, the kernel service and the red-main observer.
  The four other services are stubs with no Deployment.
- The kernel's Role cannot limit a Secret read to metadata, which is all the jobs port asks
  for: Kubernetes RBAC grants `get` on a Secret whole. It is limited to the worker namespace.
- A worker cluster other than the release's is reached with a `server`/`token`/`ca.crt` Secret,
  not a kubeconfig file: the kernel service reads those three settings and no kubeconfig.
- The replica's fake GitHub records a merge without moving the git repository's base branch,
  so every replica item builds on the seed commit; and the replica's lane runs no checks
  (`checks = []`), so `checking` passes at once there. Fix and red-check paths are covered by
  `tests/test_lane_runtime.py`, not by the replica.
- Friction found building the replica and this brief:
  `docs/findings/contributor-foundation.md`. The goldfish install run:
  `docs/goldfish/phase-1-install-smoke.md`.
