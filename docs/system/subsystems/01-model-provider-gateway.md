# Model-provider gateway

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [10. Harness provider interface](../components/10-harness-provider-interface.md) (part; SORTYARD-337).
**State:** mostly designed only. Per-stage provider, model and effort selection and provider
command templates are built; gateway endpoints (Google AI Studio, OpenRouter, Bedrock, Vertex,
a self-hosted proxy), provider kinds and a harness compatibility map are not
(SORTYARD-337 `sy-provider-kinds`, Backlog).

This subsystem answers "which model service does a stage's agent talk to, and through what".
Today the answer is fixed: a stage runs on one of two providers, `claude` or `codex`, each
meant for its own harness (Claude Code or Codex CLI) and the vendor's own endpoint, with a
subscription or the vendor's API key. That pairing is the owner's policy, not a check in code:
the command and any endpoint setting come from the deployment's provider template, and
nothing verifies them (see the gap under [What a gateway would
change](#what-a-gateway-would-change-designed-where-it-would-plug-in)). **Not verified**
whether deployed templates comply. The designed gateway adds a third kind of provider: a
base URL plus an API key, so that any harness that can be pointed at a gateway reaches models
through it, and usage for that traffic is measured in one place.

**The owner's credential model is binding here.** Gateways are the **API-key path** only.
Subscription credentials (`byos/*`) never go through a gateway or proxy (LiteLLM or any
other): a subscription stays bound to the client its terms allow, for example Claude Code
talking to Anthropic directly. Routing a subscription through a proxy would turn agentic use of
that subscription into something else (API-style traffic) and is out of scope by design. What
each provider's terms permit is not asserted here; the current terms pages are
[Anthropic consumer terms](https://www.anthropic.com/legal/consumer-terms),
[Anthropic commercial terms](https://www.anthropic.com/legal/commercial-terms),
[OpenAI terms of use](https://openai.com/policies/terms-of-use/),
[OpenRouter terms](https://openrouter.ai/terms),
[Gemini API terms](https://ai.google.dev/gemini-api/terms),
[AWS service terms](https://aws.amazon.com/service-terms/) (Bedrock),
[Google Cloud service terms](https://cloud.google.com/terms/service-terms) (Vertex). **Owner to confirm** each.

Terms used here ([Concepts](../concepts.md)): stage, Job, credential slot, lane.

## Boundary

**Inside (built):**

- The per-workspace, per-stage provider, model and effort choice: table `provider_config`
  ([0009](../../../charts/sortyard/migrations/0009_provider_config.sql#L8)), the API
  ([`get_provider_config`](../../../src/sortyard/api/handlers.py#L2623), [`update_provider_config`](../../../src/sortyard/api/handlers.py#L2630)),
  the defaults ([`PROVIDER_DEFAULTS`](../../../src/sortyard/api/handlers.py#L2569)), and the kernel's read of it
  ([`chosen`](../../../src/sortyard/services/kernel.py#L352)).
- Provider command templates `kernel.worker.providers.<p>`: argv with `{model}`, `{effort}`,
  `{stage}`, extra secrets, `env-from`, the stored credential kinds it runs on and where file
  kinds mount ([`Provider`](../../../src/sortyard/lane/worker.py#L493), parsed and checked in
  [`kernel.py`](../../../src/sortyard/services/kernel.py#L180); chart comment [`values.yaml`](../../../charts/sortyard/values.yaml#L261)).
- The choice of what a Job runs from those two ([`choice`](../../../src/sortyard/lane/worker.py#L1767)).

**Inside (designed, SORTYARD-337):** provider kinds (subscription, API key, gateway endpoint),
gateway endpoint records, the harness-to-provider compatibility map, and usage measured at the
gateway.

**Outside:**

- Storing, resolving and handing over the credential a provider uses, sign-in, and the R1/R2/R3
  machinery: [credential manager](02-credential-manager.md).
- The harness itself and how it reads its credential and endpoint (the designed adapter
  contract, SORTYARD-336): [harness runner](03-harness-runner.md).
- Usage records, prices and budgets: [budget and capacity](11-budget-and-capacity.md).
- Roles and audit of a provider change: [identity, policy and audit](09-identity-policy-audit.md).
- Settings › Providers: [console](15-console-concierge-views.md).
- Network egress to a gateway or vendor from the worker namespace:
  [infrastructure integrations](14-infrastructure-integrations.md) (**Not verified**: no egress policy for model
  endpoints was found in the chart).

## Abstractions it provides

### Built: provider configuration

| Operation | Promise | Code |
|---|---|---|
| [getProviderConfig](../../../spec/openapi.json#L19586) | For each stage (build, fix, review, view): provider, model, effort, `source` (stored or default), `applied` and a `reason` when not applied, who changed it and when. | [`get_provider_config`](../../../src/sortyard/api/handlers.py#L2623), [`_provider_entry`](../../../src/sortyard/api/handlers.py#L2581) |
| [updateProviderConfig](../../../spec/openapi.json#L19751) | Admin sets provider (`claude` or `codex`), model (a token of letters, digits and `. _ : / -`), effort (`low`, `medium`, `high` or null). Audited with before and after. | [`update_provider_config`](../../../src/sortyard/api/handlers.py#L2630) |

`applied` is true only when the chart has a template for that provider, as listed in
`SORTYARD_WORKER_PROVIDERS` ([`api.yaml`](../../../charts/sortyard/templates/api.yaml#L111)); a view entry is never applied (no
view Jobs). Defaults: build, fix and view on `claude`/`opus`; review on `codex` with effort
`high` ([`PROVIDER_DEFAULTS`](../../../src/sortyard/api/handlers.py#L2569)).

### Built: provider templates (deployment configuration, not API)

An operator sets these in Helm values under `kernel.worker.providers.<name>`; the chart
translates them into the worker's TOML spellings
([`_helpers.tpl`](../../../charts/sortyard/templates/_helpers.tpl#L184)).

| Helm value | Worker TOML key | Meaning |
|---|---|---|
| `argv` | `argv` | the agent command; `{model}`, `{effort}`, `{stage}` replaced |
| `secrets` | `secrets` | more variables the agent gets, read from Secrets |
| `effortFlag` | `effort-flag` | the flag dropped with `{effort}` when no effort is set |
| `envFrom` | `env-from` | Secrets imported whole (dropped when a stored credential is chosen, R1) |
| `credentials` | `credentials` | stored kinds it runs on, most preferred first; must be one of the four kinds |
| `credentialPaths` | `credential-paths` | where a file kind (`byos/codex`'s `auth.json`) is mounted |

Example, in the TOML form, in the kernel's configuration help ([`kernel.py`](../../../src/sortyard/services/kernel.py#L60)). A stage whose
provider has no template runs `kernel.worker.agents.<stage>`.

### Designed: provider kinds and gateways

From the roadmap note (meta-harness
`projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`, "Providers:
subscriptions, API keys and gateways"), component 10 should model three things apart:

| Concept | Values | Note |
|---|---|---|
| Harness | claude, codex, pi, others | from `sy-harness-adapters` (SORTYARD-336) |
| Provider | subscription; API key; gateway endpoint (base URL and credential) | a gateway may proxy Bedrock, Vertex or Azure, or be self-hosted such as LiteLLM |
| Compatibility map | harness × provider | Claude Code takes `ANTHROPIC_BASE_URL` or its Bedrock and Vertex modes; Codex takes a custom `model_providers` entry |

Read with the owner's credential model: the gateway row is the API-key path. A gateway's
credential is an API key for that gateway or cloud account (AI Studio, OpenRouter, Bedrock,
Vertex). A subscription is never a gateway's credential and a subscription Job never gets a
base URL that points elsewhere than its vendor. No API operation, schema or table for gateways
exists in `spec/openapi.json` or the migrations at `10397b99` (searched).

## Abstractions it depends on

| Contract | Provided today by |
|---|---|
| A resolved credential per stage run, of a kind the provider runs on | [credential manager](02-credential-manager.md): [`resolve_run`](../../../src/sortyard/credential_precedence.py#L1228), which reads the stage's provider from `provider_config` ([`_provider`](../../../src/sortyard/credential_precedence.py#L1218)) |
| A fixed map from (provider, kind) to a store kind | [`STORE_KIND`](../../../src/sortyard/credential_precedence.py#L120), [`slots.KINDS`](../../../src/sortyard/secrets/slots.py#L22): [credential manager](02-credential-manager.md) |
| A Job builder that renders argv and assembles the agent's environment by allow-list | [`manifest`](../../../src/sortyard/lane/worker.py#L1095), [`may_pass`](../../../src/sortyard/lane/worker.py#L759): [harness runner](03-harness-runner.md) |
| An admin role and an audit log | [identity, policy and audit](09-identity-policy-audit.md) |
| By design: a harness adapter contract that declares how a harness reads its credential and endpoint and reports usage in one shape | SORTYARD-336 (Backlog): [harness runner](03-harness-runner.md) |
| By design: a place to record usage the gateway measures | [budget and capacity](11-budget-and-capacity.md) (SORTYARD-310, Backlog) |

## Mechanics

### Data model

`provider_config` ([0009](../../../charts/sortyard/migrations/0009_provider_config.sql#L8)): one row per workspace and stage; `provider`
is checked `IN ('claude', 'codex')` ([L11](../../../charts/sortyard/migrations/0009_provider_config.sql#L11)). The same two values are
fixed in the API ([`PROVIDERS`](../../../src/sortyard/api/handlers.py#L2565)), the resolver
([`PROVIDERS`](../../../src/sortyard/credential_precedence.py#L118)), and the `provider` checks of `model_credential` and
`run_binding` ([0029](../../../charts/sortyard/migrations/0029_credential_precedence.sql#L18)). Migration 0009's header says workers do
not read this table; the kernel does ([`chosen`](../../../src/sortyard/services/kernel.py#L352)).

### Today's path: a stage's provider reaches the Job

```mermaid
sequenceDiagram
    participant Admin
    participant API
    participant DB as Postgres
    participant Runtime as Lane runtime
    participant Launcher
    participant Job as Worker Job
    participant Vendor as Vendor endpoint
    Admin->>API: updateProviderConfig for a stage
    API->>DB: upsert provider_config and audit
    Runtime->>DB: record_stage_run resolves a credential for that provider
    Launcher->>DB: chosen reads provider, model, effort
    Launcher->>Launcher: render template argv, keep kinds the provider runs on
    Launcher->>Job: one credential, model flags, no other model credential
    Job->>Vendor: harness calls its own vendor directly
```

A resolved credential of a kind the provider's template does not run on makes no Job
(`unrunnable`, [`_on_run`](../../../src/sortyard/lane/worker.py#L1878)).

### What a gateway would change (designed; where it would plug in)

```mermaid
flowchart LR
    PC["provider_config: stage to provider"] --> K{"provider kind"}
    K -->|subscription| S["byos slot, vendor endpoint only"]
    K -->|api key| A["byok slot, vendor endpoint"]
    K -->|gateway| G["gateway endpoint: base URL and byok-style key"]
    G --> M{"compatibility map"}
    M -->|claude code| C1["ANTHROPIC_BASE_URL or Bedrock and Vertex modes"]
    M -->|codex| C2["model_providers entry"]
    S --> J["Job: one credential, R1"]
    A --> J
    C1 --> J
    C2 --> J
```

Points in today's code a gateway touches (none changed yet):

- the provider value checks listed above (0009, 0029, API, resolver);
- the store kinds ([`KINDS`](../../../src/sortyard/secrets/slots.py#L22)) and the (provider, kind) map ([`STORE_KIND`](../../../src/sortyard/credential_precedence.py#L120));
- R1's list of model-credential variables ([`MODEL_CREDENTIALS`](../../../src/sortyard/lane/worker.py#L442)) which today
  names keys and tokens only, not endpoint variables;
- the template's `credentials` list, validated against the four kinds
  ([`kernel.py`](../../../src/sortyard/services/kernel.py#L182));
- usage capture ([11](11-budget-and-capacity.md)).

**A gap today, found in code:** an endpoint variable is not a model credential to R1. A
template's `secrets` entry such as a base-URL variable, read from a Secret without the
`sortyard.io/credential` label, passes [`may_pass`](../../../src/sortyard/lane/worker.py#L759) beside a stored subscription
credential, and a template's `argv` can carry provider flags. Nothing in code stops a
deployment from pointing a subscription Job at a proxy. **Not verified** whether any deployed
template does so; the owner's model forbids it, so the gateway design has to make the
endpoint part of the resolved provider and drop endpoint variables for `byos` Jobs.

## Intended use

- **Owner and admins** pick provider, model and effort per stage in Settings › Providers
  ([`Providers.tsx`](../../../console/src/settings/Providers.tsx#L139), which shows "Not in effect" with the reason).
- **By design**, the owner adds gateway endpoints with an API key to reach models the two
  vendors do not offer, or to reach the same models through a cloud account, and to see usage
  for all API-key traffic in one place; while the org fleet's and each user's subscriptions keep
  running directly against their vendor.
- **Other subsystems:** the credential manager reads the stage's provider; the harness runner
  renders the template; budget would read gateway usage.

## Doctrine it carries

- [R1](../doctrine.md#r1-one-credential-one-place): a Job gets exactly the resolved credential. A gateway endpoint plus its
  key must count as that one credential, and no other endpoint or key may reach the agent.
- [R2](../doctrine.md#r2-use-is-evidence-not-inference): a gateway use must be recorded from the same sealed start record; the
  gateway's own logs would be extra evidence, not the record.
- [R3](../doctrine.md#r3-fenced-writes): a gateway endpoint's key would be stored and rotated like any slot.
- The roadmap note requires the harness contract to carry R2, R5 and R10 for any new harness
  ([doctrine](../doctrine.md)).

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| Provider not `claude` or `codex` | 422 on updateProviderConfig | form error | — |
| Effort or model malformed | 422 | form error | — |
| Non-admin changes a provider | 403 (role matrix; updateProviderConfig is admin only) | — | — |
| Provider has no template in the chart | `applied: false` with `reason`; Jobs run `kernel.worker.agents`, and fail when it has none | "Not in effect: ..." | — |
| Resolved credential of a kind the provider does not run on | stay outcome `unrunnable` with a finding naming the kind | item's runs | — |
| Template renders no command | `unrunnable`, "renders no command" ([`choice`](../../../src/sortyard/lane/worker.py#L1767)) | item's runs | — |
| Any gateway failure | not applicable: not built | — | SORTYARD-337 |

## Built vs designed

**Built:** `provider_config` and its two operations; defaults; templates with argv, secrets,
env-from, credential kinds and paths; the kernel's choice; the `applied` report.

**Designed only:**

| Board | Entry | State |
|---|---|---|
| SORTYARD-337 | `sy-provider-kinds`: providers are subscriptions, API keys or gateway endpoints, with a harness compatibility map | Backlog |
| SORTYARD-336 | `sy-harness-adapters`: any harness plugs in through one adapter contract that carries the doctrine (a dependency of 337) | Backlog |
| SORTYARD-310 | `sy-usage-capture`: the parser boundary a gateway would shrink | Backlog |

Order in the roadmap note: `sy-harness-adapters`, then `sy-provider-kinds`; each a design
first, through the design workflow (SORTYARD-284, Backlog). Cancelled earlier:
SORTYARD-263 (Codex fallback on a Claude limit).

## Standing alone

A gateway subsystem on its own would expose: a registry of provider endpoints (kind, base URL,
the slot holding its API key), a compatibility map from harness to provider kind, and the
environment or flags a harness needs to reach a given endpoint. It would need from outside:
fenced storage and per-run resolution of the endpoint's key ([02](02-credential-manager.md)), a Job
builder that treats endpoint and key as one credential under R1 ([03](03-harness-runner.md)), and a
usage sink ([11](11-budget-and-capacity.md)). By the owner's model it exposes nothing for subscriptions:
those stay with the credential manager and the vendor's own client.
