# Credential manager for AI subscriptions and API keys

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [10. Harness provider interface](../components/10-harness-provider-interface.md).
**State:** partial. Slots, fenced writes, sign-in, precedence, per-Job copies and use evidence
are built, and the launcher runs a Job only on the credential its stage run resolved to;
standing start authorization is not built (SORTYARD-318), there is no console for personal
credentials or credential settings, and there is one credential workspace per installation.

The credential manager holds the model credentials agents run on: subscriptions (`byos/*`) and
API keys (`byok/*`). It signs subscriptions in, stores each value so that no stale or foreign
write can replace it, decides which one credential a stage run uses, hands that one value to
the Job and nothing else, and records the use from evidence the agent cannot forge. It never
gives a value back through the API.

It carries the owner's credential model: Sortyard gives **agentic access** to subscriptions,
not shared use. A subscription is either the **org-level agent fleet's** (a workspace-shared
credential) or **one user's** (a personal credential); both are first-class in the registry.
The owner's policy is that a subscription credential stays bound to the client its terms allow
(e.g. Claude Code talking to Anthropic directly) and never goes through a proxy such as
LiteLLM; gateways are the API-key path only ([01](01-model-provider-gateway.md)). What code
fixes is the form of delivery: a `byos/claude` value reaches the Job only as
`CLAUDE_CODE_OAUTH_TOKEN`, a `byos/codex` value only as `auth.json`
([`KINDS`](../../../src/sortyard/secrets/slots.py#L22)), and only for the matching provider
([`STORE_KIND`](../../../src/sortyard/credential_precedence.py#L120)). Code does not enforce
the client or the endpoint: the command is the deployment's provider template, which can also
pass endpoint settings ([01, the gap](01-model-provider-gateway.md#what-a-gateway-would-change-designed-where-it-would-plug-in)).
**Not verified** whether deployed templates comply. Provider terms:
[Anthropic consumer terms](https://www.anthropic.com/legal/consumer-terms),
[Anthropic commercial terms](https://www.anthropic.com/legal/commercial-terms),
[OpenAI terms of use](https://openai.com/policies/terms-of-use/). **Owner to confirm** what
each allows; this page does not assert it.

Terms used here ([Concepts](../concepts.md)): credential slot, use evidence, capacity, stay,
dispatch, Job.

## Boundary

**Inside:**

- The four credential kinds and their files ([`secrets/slots.py`](../../../src/sortyard/secrets/slots.py#L22)).
- The credential store port and its Kubernetes implementation
  ([`secrets/store.py`](../../../src/sortyard/secrets/store.py#L44), [`secrets/kubernetes.py`](../../../src/sortyard/secrets/kubernetes.py#L92)).
- The slot revision and pointer: every write, the collector, the carry-over of the earlier
  release's values ([`secrets/revision.py`](../../../src/sortyard/secrets/revision.py)).
- The registry of shared and personal credentials, settings, precedence, run binding and the
  `use` audit ([`credential_precedence.py`](../../../src/sortyard/credential_precedence.py)).
- The credential, personal-credential, settings and subscription API
  ([`api/credentials.py`](../../../src/sortyard/api/credentials.py), [`api/model_credentials.py`](../../../src/sortyard/api/model_credentials.py),
  [`api/subscriptions.py`](../../../src/sortyard/api/subscriptions.py), [`api/subscription_ports.py`](../../../src/sortyard/api/subscription_ports.py)).
- Sign-in: Codex device code over HTTP ([`services/codex_auth.py`](../../../src/sortyard/services/codex_auth.py)), Claude
  `setup-token` in a terminal Job ([`services/claude_signin.py`](../../../src/sortyard/services/claude_signin.py)) launched and stored by
  the kernel ([`services/sign_in_launcher.py`](../../../src/sortyard/services/sign_in_launcher.py)).
- The kernel's credential pool ([`services/credential_pool.py`](../../../src/sortyard/services/credential_pool.py)) and the credential
  upkeep loop ([`credential_upkeep`](../../../src/sortyard/services/kernel.py#L378)).
- The credentials namespace and its Roles ([`templates/credentials.yaml`](../../../charts/sortyard/templates/credentials.yaml)), and the
  sign-in channel and staging Secrets ([`templates/api.yaml`](../../../charts/sortyard/templates/api.yaml#L323)).

**Outside:**

- Which provider and model a stage runs on (`provider_config`, provider templates): the
  [model-provider gateway](01-model-provider-gateway.md) page.
- Building the Job's pod, the witness container and the agent's environment: the
  [harness runner](03-harness-runner.md). This subsystem gives it one credential offer and reads back the
  witness's record.
- Recording a stage transition and the waits on `model-capacity`: the
  [job orchestrator](04-job-orchestrator.md).
- Capacity marks, the failover rule and usage: [budget and capacity](11-budget-and-capacity.md).
- Principals, roles, the `can` matrix, the audit log and console browser sign-in
  ([`api/signin.py`](../../../src/sortyard/api/signin.py), [`auth/evidence.py`](../../../src/sortyard/auth/evidence.py): a person's second factor, not a model
  credential): [identity, policy and audit](09-identity-policy-audit.md).
- The rule texts R1–R10 and how evidence is sealed across the system:
  [evidence and doctrine](10-evidence-and-doctrine.md).
- The Settings screens: [console](15-console-concierge-views.md).
- Kubernetes Secrets, RBAC and Postgres themselves: [infrastructure integrations](14-infrastructure-integrations.md).

## Abstractions it provides

### Credential kinds and slots

A slot is `<kind>/<name>`. Kinds are fixed; a kind holds any number of names.

| Kind | Files a write must carry exactly | Given to the Job as |
|---|---|---|
| `byos/claude` | `CLAUDE_CODE_OAUTH_TOKEN` | environment variable |
| `byos/codex` | `auth.json` | read-only file at the template's `credential-paths` |
| `byok/anthropic` | `ANTHROPIC_API_KEY` | environment variable |
| `byok/openai` | `OPENAI_API_KEY` | environment variable |

Source: [`KINDS`](../../../src/sortyard/secrets/slots.py#L22). A typed name is slugified the same way as the
console does it ([`slugify`](../../../src/sortyard/secrets/slots.py#L44)). A personal credential's store name is
`p-<8 hex of workspace and owner>-<name>` ([`personal_name`](../../../src/sortyard/secrets/slots.py#L131)); a new shared
credential may not take that shape, and any text that names one is masked before an item's
readers see it ([`withhold_personal`](../../../src/sortyard/secrets/slots.py#L151)). The registry maps a provider and kind
to a store kind ([`STORE_KIND`](../../../src/sortyard/credential_precedence.py#L120)).

### Write-only credential API (workspace-shared)

| Operation | Promise | Code |
|---|---|---|
| [listCredentials](../../../spec/openapi.json#L19923) | Every shared credential of each kind: name, set, keys, `updated_at`, `updated_by`, keeper `status`, `capacity`, slot `revision`, and removed names with their tombstone revision. Never a value. | [`list_credentials`](../../../src/sortyard/api/credentials.py#L186) |
| [setCredential](../../../spec/openapi.json#L20090) | Add (201) or rotate (200). Admin only. A rotation must give the `revision` it read; the write is a compare-and-set. | [`set_credential`](../../../src/sortyard/api/credentials.py#L218) |
| [removeCredential](../../../spec/openapi.json#L20198) | Remove (204), leaving a tombstone. Admin; an operator for `byos` only (SY-DEC-033). Takes `?revision=`. | [`remove_credential`](../../../src/sortyard/api/credentials.py#L293) |

The store belongs to one workspace, `SORTYARD_CREDENTIAL_WORKSPACE`. Unset: every credential
operation answers 503 `credential_workspace`; another workspace's call answers 404
([`credential_access`](../../../src/sortyard/api/credentials.py#L65)). A session caller also needs the shared-write
right of its workspace role, owner or admin ([`shared_write`](../../../src/sortyard/api/credentials.py#L115)).

### Personal credentials and credential settings

| Operation | Promise | Code |
|---|---|---|
| [listPersonalCredentials](../../../spec/openapi.json#L22745) | The caller's own personal credentials. | [`list_personal_credentials`](../../../src/sortyard/api/model_credentials.py#L67) |
| [setPersonalCredential](../../../spec/openapi.json#L22930) | Add or rotate one of the caller's own; `principal_id` must be the caller (403 `not_owner`). | [`set_personal_credential`](../../../src/sortyard/api/model_credentials.py#L103) |
| [removePersonalCredential](../../../spec/openapi.json#L23156) | Remove one of the caller's own. | [`remove_personal_credential`](../../../src/sortyard/api/model_credentials.py#L140) |
| [updateStageCredentialSetting](../../../spec/openapi.json#L23243) | `credential_pin` and `credential_kind` for a stage (admin). | [`update_stage_credential_setting`](../../../src/sortyard/api/model_credentials.py#L175) |
| [updateItemCredentialSetting](../../../spec/openapi.json#L23369) | The same for one item. A pin is stored whatever it names. | [`update_item_credential_setting`](../../../src/sortyard/api/model_credentials.py#L185) |

A personal subscription has no sign-in flow: its value comes in the body of
setPersonalCredential. The sign-in flows below write workspace-shared credentials only.

### Subscription sign-in and status

| Operation | Promise | Code |
|---|---|---|
| [listSubscriptions](../../../spec/openapi.json#L20278) | Each shared subscription: `state` (valid, expiring, refresh-failed, expired, unknown), `signed_in_as`, `access_expires_at`, `capacity`, `revision`; pending sign-ins, with who started each (`started_by`), only to callers who may finish them. | [`list_subscriptions`](../../../src/sortyard/api/subscriptions.py#L807) |
| [startCodexSignIn](../../../spec/openapi.json#L20541) | A device code and verification URL; the flow gets its slot revision now. | [`start_codex_sign_in`](../../../src/sortyard/api/subscriptions.py#L232) |
| [pollCodexSignIn](../../../spec/openapi.json#L20701) | Pending, complete, failed or expired; an approved grant is exchanged and written once. | [`poll_codex_sign_in`](../../../src/sortyard/api/subscriptions.py#L313) |
| [cancelCodexSignIn](../../../spec/openapi.json#L20817) | Ends the flow. | [`cancel_codex_sign_in`](../../../src/sortyard/api/subscriptions.py#L445) |
| [startClaudeSignIn](../../../spec/openapi.json#L20940) | Records the flow and asks the kernel for a sign-in Job; one Claude flow at a time per release. | [`start_claude_sign_in`](../../../src/sortyard/api/subscriptions.py#L529) |
| [pollClaudeSignIn](../../../spec/openapi.json#L21100) | The step it is at (`reason`), the authorize link while it waits for the code, then complete once the kernel stored the token for this flow. | [`poll_claude_sign_in`](../../../src/sortyard/api/subscriptions.py#L617) |
| [submitClaudeSignIn](../../../spec/openapi.json#L21216) | Hands the person's code to the Job, and keeps the Claude account they say it is for (`account`), which becomes `signed_in_as`. | [`submit_claude_sign_in`](../../../src/sortyard/api/subscriptions.py#L687) |
| [cancelClaudeSignIn](../../../spec/openapi.json#L21368) | Stops the Job, unless it is already storing. | [`cancel_claude_sign_in`](../../../src/sortyard/api/subscriptions.py#L715) |

`credential_state` thresholds: a Claude token under 30 days from expiry is expiring; a Codex
token under 3 days and not refreshed for 3 days is expiring
([`credential_state`](../../../src/sortyard/api/subscriptions.py#L910)).

The CredentialCustody operations ([listCredentialCustodies](../../../spec/openapi.json#L14025) and the
four after it) are (design, not served); their schema is about GitHub write credentials.

### Kernel-side contracts

| Contract | Promise | Code |
|---|---|---|
| `CredentialStore` port | `create` a value object once, never modified; `discard`; `fetch` (kernel only). Chosen by the `sortyard.credential_stores` entry point named by `SORTYARD_CREDENTIAL_STORE`. | [`store.py`](../../../src/sortyard/secrets/store.py#L44), [`resolve`](../../../src/sortyard/secrets/store.py#L60) |
| Fenced write | One compare-and-set per write; refused with `stale_revision`, `revision_required` or `foreign_slot`. | [`write`](../../../src/sortyard/secrets/revision.py#L169), [`_compare_and_set`](../../../src/sortyard/secrets/revision.py#L219), [`Refused`](../../../src/sortyard/secrets/revision.py#L67) |
| Revision issue | A sign-in gets its revision once, at launch. | [`issue`](../../../src/sortyard/secrets/revision.py#L126) |
| Resolution | One credential, or none with a reason, for a stage run. | [`resolve`](../../../src/sortyard/credential_precedence.py#L300), [`resolve_run`](../../../src/sortyard/credential_precedence.py#L1228) |
| Run record | Bind, inherit and resolve the run of a stay as its transition is recorded. | [`record_stage_run`](../../../src/sortyard/credential_precedence.py#L1339), [`resolved_runs`](../../../src/sortyard/credential_precedence.py#L1396) |
| Credential pool | Offers slot, value `ref`, revision, file, marker and scope; never a value. | [`StoreCredentialPool`](../../../src/sortyard/services/credential_pool.py#L40), [`_offer`](../../../src/sortyard/services/credential_pool.py#L182) |
| Use audit | One `use` audit entry per Job attempt from the witness's sealed record. | [`record_credential_use`](../../../src/sortyard/credential_precedence.py#L1451) |

## Abstractions it depends on

| Contract | Provided today by |
|---|---|
| A relational store with transactions, row locks and advisory locks | Postgres ([infrastructure](14-infrastructure-integrations.md)); every write takes the registry lock, then `credential:<slot>`, then the slot row ([`lock_for_write`](../../../src/sortyard/credential_precedence.py#L384)) |
| Opaque immutable blob storage with labels and namespaced RBAC | Kubernetes Secrets in `sortyard-credentials` ([`credentials.yaml`](../../../charts/sortyard/templates/credentials.yaml#L38)); [infrastructure](14-infrastructure-integrations.md) |
| Principals, workspace roles and a permission check | [`principals.can`](../../../src/sortyard/principals.py#L217) and the operation matrix: [identity, policy and audit](09-identity-policy-audit.md) |
| An append-only two-party audit log | `store.record`: [identity, policy and audit](09-identity-policy-audit.md) |
| A stage's provider | `provider_config` read by [`_provider`](../../../src/sortyard/credential_precedence.py#L1218): [model-provider gateway](01-model-provider-gateway.md) |
| A Job launcher that copies one value into a Job-owned immutable Secret and builds the agent's environment by allow-list | [`KubeJobs.launch`](../../../src/sortyard/lane/jobs.py#L417), [`manifest`](../../../src/sortyard/lane/worker.py#L1095): [harness runner](03-harness-runner.md) |
| A witness that seals the start of the agent on its credential | [`witness`](../../../src/sortyard/services/worker.py#L1397): [harness runner](03-harness-runner.md) |
| A transition recorder that calls the run path for build, fix and review | lane runtime ([`runtime.py`](../../../src/sortyard/lane/runtime.py#L45)): [job orchestrator](04-job-orchestrator.md) |
| Capacity marks per write | [`secrets/capacity.py`](../../../src/sortyard/secrets/capacity.py): [budget and capacity](11-budget-and-capacity.md) |
| Provider identity endpoints | OpenAI's device-code issuer (`SORTYARD_CODEX_ISSUER`, [`HttpCodexIssuer`](../../../src/sortyard/services/codex_auth.py#L51)); the `claude` CLI in the sign-in image |

## Mechanics

### Data model

| Table | Migration | Holds |
|---|---|---|
| `provider_config` | [0009](../../../charts/sortyard/migrations/0009_provider_config.sql#L8) | provider, model, effort per stage (read here for the stage's provider) |
| `sign_in_flow` | [0012](../../../charts/sortyard/migrations/0012_subscription_sign_in.sql#L17), [0013](../../../charts/sortyard/migrations/0013_claude_sign_in.sql#L8), [0032](../../../charts/sortyard/migrations/0032_credential_slot_pointer.sql#L77) | one row per sign-in; grant fields while pending, never a token; `revision`, `start_revision`; `account` ([0060](../../../charts/sortyard/migrations/0060_sign_in_account.sql)) |
| `credential_status` | [0012](../../../charts/sortyard/migrations/0012_subscription_sign_in.sql#L44) | who signed in, access expiry, keeper outcome; bound to the write by `revision` |
| `credential_capacity` | [0014](../../../charts/sortyard/migrations/0014_credential_capacity.sql#L10) | out-of-capacity marks ([11](11-budget-and-capacity.md)) |
| `model_credential` | [0029](../../../charts/sortyard/migrations/0029_credential_precedence.sql#L12) | the registry: id (= slot), scope, owner, provider, kind, expiry, revoked, pending |
| `credential_setting` | [0029](../../../charts/sortyard/migrations/0029_credential_precedence.sql#L38) | `credential_pin`, `credential_kind` per stage or item |
| `run_binding` | [0029](../../../charts/sortyard/migrations/0029_credential_precedence.sql#L56) | each stage run's binding and its recorded resolution |
| `credential_slot` | [0032](../../../charts/sortyard/migrations/0032_credential_slot_pointer.sql#L14) | one revision and pointer per slot; tombstones; a trigger refuses deletes and non-increasing revisions ([L53](../../../charts/sortyard/migrations/0032_credential_slot_pointer.sql#L53)) |
| `credential_value` | [0032](../../../charts/sortyard/migrations/0032_credential_slot_pointer.sql#L66) | every value object made: `pending`, `live`, `superseded`, `refused`, `collecting` |

Values are never in Postgres. Each value is its own Secret `sortyard-credential-v-<digest>` in
`sortyard-credentials`, `immutable: true`, labelled `sortyard.io/credential` plus kind and name
labels ([`create`](../../../src/sortyard/secrets/kubernetes.py#L122)). The API and kernel may only create, get and
delete Secrets there ([`credentials.yaml`](../../../charts/sortyard/templates/credentials.yaml#L38)). A keeper's report of a value
is a `sortyard.io/credential-status` label on its Secret, read as metadata only
([`status`](../../../src/sortyard/secrets/kubernetes.py#L163)).

### Value object life

```mermaid
stateDiagram-v2
    [*] --> pending: recorded, then Secret created
    pending --> live: compare-and-set moves the slot pointer
    pending --> refused: compare-and-set refused
    live --> superseded: a later write or a removal
    refused --> collecting: after the grace
    superseded --> collecting: after the grace
    pending --> collecting: write never finished, after the grace
    collecting --> [*]: Secret deleted, row deleted
```

The grace is 600 s, so a launch that read the pointer just before it moved still copies the
value ([`GRACE`](../../../src/sortyard/secrets/revision.py#L64), [`collect`](../../../src/sortyard/secrets/revision.py#L424)). The kernel's upkeep loop runs `adopt`
then `collect` each pass ([`credential_upkeep`](../../../src/sortyard/services/kernel.py#L378)).

### Precedence

[`resolve`](../../../src/sortyard/credential_precedence.py#L300) for one stage run; the first step that yields a usable credential decides:

1. stage pin; 2. item pin; 3. the bound principal's personal credential for the stage's
   provider; 4. the workspace's shared one; 5. none.

`credential_kind` (stage's, else item's, else `prefer_subscription`) selects subscription or
key in steps 3 and 4; among names the store's [`default_name`](../../../src/sortyard/secrets/slots.py#L114) rule picks.
An unusable pin never falls through: it stops with `pin_missing`, `pin_revoked`,
`pin_expired`, `pin_wrong_provider`, `pin_unsupported` (a kind the provider's template does not
list) or `pin_unauthorized` ([`_pin`](../../../src/sortyard/credential_precedence.py#L234)).
Otherwise the reason is `no_credential` or `not_permitted`. The view stage uses none.

### Main path: a stored credential reaches one Job and its use is recorded

```mermaid
sequenceDiagram
    participant Admin
    participant API
    participant DB as Postgres
    participant Store as Credentials namespace
    participant Runtime as Lane runtime
    participant Launcher
    participant Job as Worker Job
    participant Witness
    Admin->>API: setCredential with files and revision
    API->>DB: claim slot, take registry and slot locks, audit add or rotate
    API->>DB: record value ref as pending
    API->>Store: create immutable value Secret
    API->>DB: compare-and-set moves pointer, revision plus one
    Runtime->>DB: record_stage_run binds and resolves the run
    Launcher->>DB: read resolved credential id and scope
    Launcher->>DB: pool checks registry under the registry lock
    Launcher->>Store: fetch the value of that ref
    Launcher->>Job: create Job and its own immutable credential Secret
    Job->>Witness: keyed launched word just before exec
    Witness-->>Job: keyed sealed ack after durable write
    Job->>Job: exec the agent with the one credential
    Launcher->>DB: use_record checked, record_credential_use writes one use audit
```

Code for each step: [`set_credential`](../../../src/sortyard/api/credentials.py#L218) and [`fenced`](../../../src/sortyard/api/credentials.py#L369);
[`record_stage_run`](../../../src/sortyard/credential_precedence.py#L1339); [`_on_run`](../../../src/sortyard/lane/worker.py#L1878) and
[`StoreCredentialPool.credential`](../../../src/sortyard/services/credential_pool.py#L108); the copy in
[`KubeJobs.launch`](../../../src/sortyard/lane/jobs.py#L447); the agent environment in [`manifest`](../../../src/sortyard/lane/worker.py#L1161);
[`_hand_over`](../../../src/sortyard/services/worker.py#L1186), [`_await_sealed`](../../../src/sortyard/services/worker.py#L1231), [`_carry`](../../../src/sortyard/services/worker.py#L1313);
[`use_record`](../../../src/sortyard/lane/worker.py#L1607), [`record_credential_use`](../../../src/sortyard/credential_precedence.py#L1451).

A stay with no run binding (no principal took the action) runs on the pool's first usable
shared credential of the template's kinds, as before the registry
([`chosen`](../../../src/sortyard/lane/worker.py#L1747), [`usable`](../../../src/sortyard/services/credential_pool.py#L70)). The pool never offers a
personal credential or another workspace's to such a Job.

A run on a provider whose template lists no stored kind but declares secrets of its own
(`runs_on_declared`) resolves to no credential and no reason, and its Job runs on those declared
secrets. Of the lane's and the template's entries that read a model credential source, `manifest`
passes the provider's own one alone (`declared_credential`), and no whole-Secret import (R1).
What a declared secret is, is judged by every name its Secret and key is read under
(`source_names`): another harness's credential is never chosen (`of_another_harness`), and the
endpoint variables stay only with one known to be an API key (`may_use_endpoints`). A provider
setting (an endpoint, an organization id) is no credential, though its name holds the provider's
(`known_credential`), whatever Secret and key it is mapped to: a template that declares only settings does not run on declared secrets.
The run records the provider it was resolved on, and a stage configured on another one since makes
no Job: the item stops with the reason, and a retry resolves again.
A pin, or a principal who may not start the stage, still stops it.

### Claude sign-in

```mermaid
sequenceDiagram
    participant Person
    participant API
    participant Channel as Channel Secret
    participant Kernel as Sign-in launcher
    participant SJob as Sign-in Job
    participant Staging as Staging Secret
    Person->>API: startClaudeSignIn with a name
    API->>API: reserve slot, record start_revision, flow pending
    API->>Channel: requested, flow and name
    Kernel->>Channel: claim flow, requested to admitting
    Kernel->>Kernel: issue gives the flow its revision once
    Kernel->>SJob: create Job with SORTYARD_SIGN_IN_REVISION
    SJob->>Channel: awaiting_code and authorize link
    Person->>API: pollClaudeSignIn, then submitClaudeSignIn with the code
    API->>Channel: code written into data
    SJob->>Staging: token staged under the flow key with its revision
    Kernel->>Kernel: revision.write compare-and-set against the given revision
    Kernel->>Staging: unstage
    Person->>API: pollClaudeSignIn finds the write named for the flow, complete
```

The sign-in Job's account may get and patch the channel and patch the staging Secret, and
nothing else ([`api.yaml`](../../../charts/sortyard/templates/api.yaml#L357)). Code: [`start_claude_sign_in`](../../../src/sortyard/api/subscriptions.py#L529),
[`pass_once`](../../../src/sortyard/services/sign_in_launcher.py#L167), [`_store_staged`](../../../src/sortyard/services/sign_in_launcher.py#L271),
[`stage`](../../../src/sortyard/secrets/kubernetes.py#L235), [`sign_in`](../../../src/sortyard/services/claude_signin.py#L386). Codex does the same
in the API alone: the revision is issued at start and the poll that sees the grant approved
exchanges it and writes `auth.json` ([`start_codex_sign_in`](../../../src/sortyard/api/subscriptions.py#L232)).

## Intended use

- **Owner and admins** add API keys and sign the fleet's subscriptions in (Settings ›
  Subscriptions, API keys; [console](15-console-concierge-views.md)), rotate and remove them, and pin a credential
  to a stage or item when one account should do a kind of work.
- **Operators** sign subscriptions in and remove them, never API keys (SY-DEC-033).
- **Members** add their own personal credentials; their runs use them before the fleet's. No
  console screen for personal credentials or settings exists at `10397b99` (searched
  `console/src`): they are API-only.
- **The kernel** resolves, selects, copies and records; it alone reads a value.
- **Other subsystems:** the [harness runner](03-harness-runner.md) receives one offer per Job;
  [budget and capacity](11-budget-and-capacity.md) marks and reads credentials; the [gateway](01-model-provider-gateway.md) would add a
  provider kind that resolves to an API key plus a base URL.

## Doctrine it carries

- [R1](../doctrine.md#r1-one-credential-one-place): one resolved credential per Job. The pool and the resolver choose one;
  the launcher drops every other model-credential source in one place
  ([`may_pass`](../../../src/sortyard/lane/worker.py#L759), [`MODEL_CREDENTIALS`](../../../src/sortyard/lane/worker.py#L442)). A resolved run's Job never
  moves to another credential, even on capacity ([`_failover`](../../../src/sortyard/lane/worker.py#L2473)).
- [R2](../doctrine.md#r2-use-is-evidence-not-inference): the only `use` audit comes from the witness's sealed record, checked
  under the attempt's start key against the Job's slot, scope and name.
- [R3](../doctrine.md#r3-fenced-writes): every write, sign-in, refresh, removal and carry-over goes through
  [`revision.write`](../../../src/sortyard/secrets/revision.py#L169). Values are immutable Secrets; Jobs get a copy.
- [R10](../doctrine.md#r10-the-agent-cant-change-what-judges-it): the witness, the start key and the value copy sit where the agent
  cannot write. Open here: Codex's `auth.json` written by the estate wrapper lands on a
  disk-backed volume (see the R10 table in [doctrine](../doctrine.md#r10-the-agent-cant-change-what-judges-it)).

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| No credential workspace configured | 503 `credential_workspace` on every credential and subscription operation | Settings pages show the error | — |
| Another workspace calls | 404 `not_found` | — | — |
| Store unreachable or misconfigured | 503 `credential_store` | "The credential store is not answering. Nothing was changed." (Subscriptions); error on load elsewhere | — |
| A submitted Claude code or a cancel was sent to the channel and got no answer | 503 `outcome_unknown` | "It is not known whether the code was taken" (or the sign-in cancelled); the next poll says | — |
| Write against an old revision | 409 `stale_revision` | "The change could not be confirmed..." retry text ([`credential-store.ts`](../../../console/src/settings/credential-store.ts#L224)) | — |
| Rotation or removal without a revision | 409 `revision_required` | as above | — |
| Slot held by another workspace | 409 `foreign_slot` | as above | — |
| Wrong files for the kind | 422 `credential_keys` | — | — |
| Name with no letter or digit | 422 `credential_slot` | — | — |
| A session member or viewer writes a shared credential | 403 `role` | — | — |
| Personal credential of another principal | 403 `not_owner` | — | — |
| Claude sign-in while one is pending | 409 `sign_in_pending` | Subscriptions says that one is under way and who started it, and shows it | — |
| Codex device code turned off for the account | 422 `device_code_off` | message to turn it on | — |
| Codex issuer down | 503 `provider` | — | — |
| A sign-in's token lands after a rotation or removal | flow `failed` with the refusal text on poll | Subscriptions shows the reason and Start again | — |
| Stage run resolves to nothing, or a pin it may not use | stay outcome `unrunnable`, `detail.unresolved` {stage, step, why}; `stage_run` on [listItemRuns](../../../spec/openapi.json#L17495) | item's runs | — |
| Resolved credential removed, revoked, re-registered or moved to another scope or owner before Job selection | `unrunnable`; the stored finding "not stored now, or no longer the run's... retry" ([`_on_run`](../../../src/sortyard/lane/worker.py#L1878)) is served withheld on listItemRuns ([`_finding`](../../../src/sortyard/api/handlers.py#L1944)); the pool checks the slot's current registry ownership and scope ([`credential`](../../../src/sortyard/services/credential_pool.py#L108)). A rotation in place is not a failure: the pool offers the rotated value | item's runs | — |
| Credential rotated after Job selection | no failure: the Job runs on an immutable copy of the value object chosen, copied into its own Secret at launch ([`manifest`](../../../src/sortyard/lane/worker.py#L1132)). Only a choice made by an earlier release, which carries seal fields, is refused at pod start when the value changed ([`_check_seal`](../../../src/sortyard/services/worker.py#L315)) | item log | — |
| Value object collected before the Job copied it | Job gets no copy; launcher raises `JobsError` ([`_credential_files`](../../../src/sortyard/lane/worker.py#L2027)) | **Not verified** how this surfaces | — |
| Witness never acknowledges | the agent does not exec; push reports failure "the witness did not seal..." ([`_await_sealed`](../../../src/sortyard/services/worker.py#L1231)) | item log | — |
| Credential with only the retired Claude login file | never chosen by the pool ([`_retired`](../../../src/sortyard/services/credential_pool.py#L163)) | listed as set | — |
| Subscription near expiry | `state: expiring` with reason on listSubscriptions | badge on Subscriptions | — |

## Built vs designed

**Built (in code at `10397b99`):** the four kinds and named slots; the store port and the
Kubernetes store; R3 revisions, tombstones, pointers and the collector; carry-over from the
earlier shared Secrets; the registry with shared and personal scopes; settings and precedence;
run binding and resolution recorded on each stay; the pool; per-Job immutable copies; the
witness and the `use` audit; Codex and Claude sign-in; subscription status.

**Partial or open:**

- Credential selection is enforced: the kernel wires the resolved run into the launcher
  ([`resolved_run`](../../../src/sortyard/services/kernel.py#L432)), which requires that run's
  credential and makes no Job when it cannot give it
  ([`_on_run`](../../../src/sortyard/lane/worker.py#L1878)). Standing start authorization
  (who may start a run on a credential at all) is separate work: SORTYARD-318 (In Progress).
  Binding every run is the intended policy; PR #339 (held deliberately) adds standing start
  authorization, a per-run `enforced` flag and an opt-in scheduler gate for unattended starts,
  both off by default, so legacy unbound runs keep running. On main a stay with no bound run
  still runs on the pool's choice
  ([component 10](../components/10-harness-provider-interface.md)).
- SORTYARD-285 `sy-use-evidence-exec-window` (In Progress on the board): the exec-window fix
  is merged in code (`_await_sealed`); [where we are](../where-we-are.md) says it is not installed.
- One credential workspace per installation; a replica collides on the credentials namespace:
  SORTYARD-286 `sy-replica-credential-namespace` (Backlog).
- `expires_at` exists in the registry and the resolver honours it, but no served operation
  sets it (setPersonalCredential passes none to [`set_credential`](../../../src/sortyard/credential_precedence.py#L457)).
- The keeper that refreshes Codex logins on Pegasus is an estate CronJob, not in this repo
  ([operations](../operations.md#what-runs-on-pegasus)). **Not verified** that it writes through the fenced path.
- No console for personal credentials or credential settings.
- Provider kinds beyond the four (gateways, other harnesses): SORTYARD-337 `sy-provider-kinds`
  and SORTYARD-336 `sy-harness-adapters` (both Backlog); see [01](01-model-provider-gateway.md).
- CredentialCustody (design, not served); SORTYARD-32 (credential custody, auth broker, pool) is
  Cancelled.
- Done and related: SORTYARD-292 (API Role narrowed on the old shared Secrets).

## Standing alone

Given a transactional database, a blob store with immutable objects, and an identity service
that answers "may this principal start a stage here", this subsystem could stand as a
credential broker for agent runners. It would expose: write-only credential CRUD with fenced
revisions; subscription sign-in for CLIs that have no device code (a terminal Job) or have one
(HTTP); per-run resolution with pins and personal-before-shared precedence; an offer that names
an immutable value object, never a value; and a use-evidence check (a sealed record under a
per-attempt key). It would need from outside: a launcher that copies one value into the run's
sandbox and strips every other model credential, and a witness process in that sandbox. Its
hard edges today are Kubernetes-specific (the store, the sign-in Job, the channel Secrets) and
the single credential workspace; the `CredentialStore` entry point is the seam for another
vault.
