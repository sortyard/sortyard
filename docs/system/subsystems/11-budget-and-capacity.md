# Budget and capacity

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [15. Budget and capacity](../components/15-budget-and-capacity.md), [10. Harness provider interface](../components/10-harness-provider-interface.md) (capacity per credential).
**State:** partial. Reactive capacity handling is built (per-credential marks, failover, a
by-need wait and one escalation per episode). Usage records, prices, budgets and any warning
before a limit are designed only (SY-DEC-029; SORTYARD-308 to 313, all Backlog).

This subsystem decides what happens when a model account runs out, and, by design, how much
work Sortyard may spend. Today it only reacts: a Job that reports its account out of capacity
marks that credential exhausted until a reset, the same dispatch reruns on another credential
if one is free, and otherwise the item waits until the first credential is back. Nothing
measures spend, nothing slows dispatch down before a limit, and nothing warns before a weekly
limit. The agent's own token counts exist only as trace data.

Terms used here ([Concepts](../concepts.md)): capacity, need, stay, dispatch, escalation, ask,
credential slot.

## Boundary

**Inside:**

- The capacity line contract between the agent command and the worker (exit 75).
- Capacity marks per credential write ([`secrets/capacity.py`](../../../src/sortyard/secrets/capacity.py),
  [`credential_capacity`](../../../charts/sortyard/migrations/0014_credential_capacity.sql#L10)).
- The failover rule and the model-capacity wait ([`_failover`](../../../src/sortyard/lane/worker.py#L2473),
  [`capacity_wait`](../../../src/sortyard/kernel/preflight.py#L66), [`stored_wait`](../../../src/sortyard/lane/worker.py#L2551),
  [`capacity_back`](../../../src/sortyard/lane/worker.py#L2564)).
- The one escalation per lane episode and the `model-capacity` ask.
- The `capacity` field shown on credential and subscription lists.
- By design: usage records, the price table, budgets, the `budget` need and the usage API
  (SY-DEC-029).

**Outside:**

- Which credentials exist, their writes and the pool that offers them:
  [credential manager](02-credential-manager.md). This subsystem marks and reads; it never writes a credential.
- The state table's `capacity = "waiting"` transitions and the need-owner loop that ends a
  wait: [workflow management](05-workflow-management.md) and the [job orchestrator](04-job-orchestrator.md).
- The agent's run, its exit status and its sealed answer: the [harness runner](03-harness-runner.md).
- The asks list and escalation addressees: the [task tracker](08-task-tracker.md).
- Trace spans and `trace_job`: [infrastructure integrations](14-infrastructure-integrations.md).
- Settings › API keys and Subscriptions badges: the [console](15-console-concierge-views.md).
- Measuring usage in one place for API-key traffic: the designed [gateway](01-model-provider-gateway.md).

## Abstractions it provides

### The capacity line (agent to worker)

An agent command that exits **75** (EX_TEMPFAIL) with a last line
`{"capacity":{"reset":"<ISO 8601 with offset>"|null}}` reports its account out of capacity
([`CAPACITY_STATUS`](../../../src/sortyard/services/worker.py#L244), [`_capacity`](../../../src/sortyard/services/worker.py#L655)). The worker answers
`{"outcome":"capacity","head":<start head>,"reset":<UTC or null>}`. Exit 75 without that line is
a failed result. Who prints the line is the agent wrapper in the worker image (the estate
agent), outside this repo: **Not verified** here how it detects a limit for each CLI.

### Capacity marks

| Contract | Promise | Code |
|---|---|---|
| `marker_of` | What changes when a credential is written again: `updated_at`, revision, generation. | [L28](../../../src/sortyard/secrets/capacity.py#L28) |
| `out_of_capacity`, `marked` | Of given credentials, those whose mark is ahead of now and for their current write. | [L35](../../../src/sortyard/secrets/capacity.py#L35), [L46](../../../src/sortyard/secrets/capacity.py#L46) |
| `CredentialPool.exhaust` | Mark a credential out until a time, for that write; a late result for a replaced write marks nothing. | [Protocol](../../../src/sortyard/lane/worker.py#L571), [`exhaust`](../../../src/sortyard/services/credential_pool.py#L173) |
| `CredentialPool.usable` | Usable credentials of the kinds in order, and, when all are out, the earliest return time. | [`usable`](../../../src/sortyard/services/credential_pool.py#L70) |

### What the API shows

| Operation | Field | Code |
|---|---|---|
| [listCredentials](../../../spec/openapi.json#L19923) | `capacity: {state: ok or exhausted, until}` per credential | [`capacity_of`](../../../src/sortyard/api/credentials.py#L154) |
| [listSubscriptions](../../../spec/openapi.json#L20278) | the same per subscription | [`list_subscriptions`](../../../src/sortyard/api/subscriptions.py#L792) |
| [listProjectAsks](../../../spec/openapi.json#L16024) | an item waiting on `model-capacity` asks once the runtime escalated it, while the wait lasts | [`asks.py`](../../../src/sortyard/kernel/asks.py#L145) |
| [getItem](../../../spec/openapi.json#L16956) | the stop's cause `model-capacity` | [`stop_of`](../../../src/sortyard/api/handlers.py#L2798) |
| [listItemRuns](../../../spec/openapi.json#L17495) | the `waiting` stay's detail: `need`, `reset`, `until`, `kinds` | [`stored_wait`](../../../src/sortyard/lane/worker.py#L2551) |

The console shows "out of quota until <time>" from `capacity`
([`quotaText`](../../../console/src/settings/credential-store.ts#L25)) on Settings › API keys and Subscriptions.

No served operation reads usage or budgets. No budget or usage operation is in
`spec/openapi.json` at all, served or design (searched operationIds).

## Abstractions it depends on

| Contract | Provided today by |
|---|---|
| A pool of named credentials with a stable per-write marker and an immutable value per offer | [credential manager](02-credential-manager.md): [`StoreCredentialPool`](../../../src/sortyard/services/credential_pool.py#L40) |
| A per-run resolved credential that never moves | [credential manager](02-credential-manager.md): `resolved` on the Job's choice ([`_on_run`](../../../src/sortyard/lane/worker.py#L1878)) |
| A worker that reports an attested exit status and answer | [harness runner](03-harness-runner.md): [`_report`](../../../src/sortyard/services/worker.py#L1798) |
| A durable workflow with by-need waits, limits and a need owner polled each pass | [job orchestrator](04-job-orchestrator.md): [`waiting`](../../../src/sortyard/lane/runtime.py#L396) |
| A state table whose model stages take `capacity` to `waiting` | [workflow management](05-workflow-management.md): [`item_states.toml`](../../../src/sortyard/kernel/item_states.toml#L190) |
| An escalation ledger with an idempotency key | [job orchestrator](04-job-orchestrator.md): `ledger.escalate` ([`runtime.py`](../../../src/sortyard/lane/runtime.py#L563)) |
| An asks list that ranks what a person must answer | [task tracker](08-task-tracker.md) |
| Per-Job agent stats and spans | [infrastructure integrations](14-infrastructure-integrations.md): [`trace_job`](../../../charts/sortyard/migrations/0027_traces.sql#L19) |
| By design: principal and acting identity on a run | [credential manager](02-credential-manager.md) `run_binding`; [identity, policy and audit](09-identity-policy-audit.md) |
| By design: usage in one shape across harnesses | `sy-harness-adapters` (SORTYARD-336) and gateways ([01](01-model-provider-gateway.md)) |

## Mechanics

### Data model

| Table | Migration | Holds |
|---|---|---|
| `credential_capacity` | [0014](../../../charts/sortyard/migrations/0014_credential_capacity.sql#L10) | `slot` (primary key), `marker`, `until`, `recorded_at`. Never a value. |
| `trace_job` | [0027](../../../charts/sortyard/migrations/0027_traces.sql#L19) | per Job attempt: `result` with `stats` (tokens, turns, tool calls, command classes) |

One row per slot: a new mark replaces the last ([`EXHAUST`](../../../src/sortyard/secrets/capacity.py#L21)). A mark
counts only while `until > now` and `marker` equals the current write's marker, so a rotation
or removal ends it without touching the row.

Usage today is the agent's own report: the `stats` fields in
[`STATS`](../../../src/sortyard/kernel/trace_ids.py#L23) (input, output, cache read and cache write tokens, turns,
tool calls, compactions, peak context, durations, command-class counts), cleaned by the worker
and again by the kernel, written to `trace_job.result` by [`JobTraces.ended`](../../../src/sortyard/lane/traces.py#L131)
and to spans. A Job's result also leaves them on its finished stay (`stats` in `item_run.detail`, served
by `GET /items/{id}/runs`). When the stay ended before the result was read (its limit, a withdrawal), the
launcher writes them there as it collects the Job, from the final result of the dispatch's last attempt, by
[`stats_on_stay`](../../../charts/sortyard/migrations/0060_stats_of_the_last_attempt.sql).
They are not priced, not summed and not read by any decision.

### Timing

[`capacity_wait`](../../../src/sortyard/kernel/preflight.py#L66): `until` = reset + 300 s margin; 3600 s when no
reset was given or it cannot be read; never more than 7 days
([constants](../../../src/sortyard/kernel/preflight.py#L63)). The need is `model-capacity`
([L62](../../../src/sortyard/kernel/preflight.py#L62)); `at_limit: closed`, so the wait closing sends the item back
to planning. Failover makes at most 16 extra Jobs per dispatch ([`FAILOVERS`](../../../src/sortyard/lane/worker.py#L456))
and none when less than 120 s of the stay's limit is left ([`MIN_RUN`](../../../src/sortyard/lane/worker.py#L196)).

### Main path: a Job runs out of capacity

```mermaid
sequenceDiagram
    participant Agent as Agent command
    participant Push as Worker push
    participant Launcher
    participant Pool as Credential pool
    participant DB as Postgres
    participant Runtime as Lane runtime
    Agent->>Push: exit 75 with the capacity line
    Push->>Launcher: outcome capacity, head, reset
    Launcher->>Launcher: outcome_of adds capacity_wait until reset plus margin
    Launcher->>Pool: exhaust slot for its marker until the wait end
    Pool->>DB: upsert credential_capacity
    alt Job ran on a resolved run credential
        Launcher->>Runtime: outcome capacity, item waits on model-capacity
    else another credential of the kinds is usable and time is left
        Launcher->>Launcher: start the same dispatch again as job-f1 and so on
    else every credential is out
        Launcher->>Runtime: outcome capacity with stored_wait until the first is back
    end
    Runtime->>Runtime: escalate once per lane and reset hour
    loop each observer pass
        Runtime->>Pool: capacity_back asks usable for the wait kinds
    end
    Runtime->>Runtime: wait closes, item back to planning and preflight
```

Code: [`_report`](../../../src/sortyard/services/worker.py#L1809), [`outcome_of`](../../../src/sortyard/lane/worker.py#L1447),
[observer hand-off](../../../src/sortyard/lane/worker.py#L2176), [`_failover`](../../../src/sortyard/lane/worker.py#L2473),
[`exhaust`](../../../src/sortyard/services/credential_pool.py#L173), [`waiting`](../../../src/sortyard/lane/runtime.py#L403),
[escalation key](../../../src/sortyard/lane/runtime.py#L563).

Before a launch, the same pool decides too: if every stored credential of the template's kinds
is marked, the dispatch makes no Job and answers `capacity` with `stored_wait` at once
([`_credential`](../../../src/sortyard/lane/worker.py#L1791), [`_launch`](../../../src/sortyard/lane/worker.py#L1854)). A pinned choice whose
credential was marked, rotated or removed since it was pinned is chosen again
([`_recheck`](../../../src/sortyard/lane/worker.py#L1814)).

### The item's states

```mermaid
stateDiagram-v2
    building --> waiting: capacity
    fixing --> waiting: capacity
    reviewing --> waiting: capacity
    waiting --> planning: wait closes at until, or a kind is usable again
    planning --> building: preflight passes and dispatches
```

From the table ([`item_states.toml`](../../../src/sortyard/kernel/item_states.toml#L326)): `capacity = "waiting"` in building,
reviewing, fixing and the after-fix states. The wait holds no slot. SY-DEC-017's accepted cost
holds: the item returns through planning and rebuilds.

### Designed: usage and budgets (SY-DEC-029, not built)

- **Usage record per stay**, in the stay's outcome detail, from the attested answer: provider,
  model, four token counts, wall seconds, `cost` with a basis, `list_equivalent`, source,
  price version. No usage table and no counters: every total is a query, recomputed on read.
- **Price table** as a data file (`src/sortyard/usage/prices.toml`, absent at `10397b99`).
- **Subscriptions** record tokens and a list-price equivalent, never shown as billed money.
- **Attribution** to principal, acting identity, credential id and scope from the run binding.
- **Budgets** by scope (workspace, project, acting identity), calendar month, limit in money
  equivalent or tokens. A spent budget refuses new admissions and holds the next dispatch on a
  `budget` need, giving the slot back; it never stops a running stay. One escalation per budget
  episode.
- **Parsers** per agent CLI behind a `UsageParser` port in the `sortyard.usage_parsers` entry
  point group, reading only attested stdout and exit status.

The roadmap note (meta-harness `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`,
"Providers") adds: when API-key traffic goes through a gateway, usage is measured there for
every harness, and per-harness parsing shrinks to the subscription case, since subscriptions
never go through a gateway. The meta-harness `projects/sortyard/FIX-CHECKLIST.md` asks for
usage per subscription and per job class, slowing before a limit, and a warning before a
weekly limit.

## Intended use

- **Owner:** see what each subscription and key is used for, cap spend per workspace or
  project, and be warned before a weekly subscription limit (designed only).
- **Operators:** see which credentials are out and until when (Settings badges); answer the
  `model-capacity` ask by adding or rotating a credential, which ends the wait on the next pass.
- **The kernel:** keep lanes moving across several named credentials (owner intent I106) and
  park items instead of failing their limits.
- **Evals and tuning** (component 16) would read per-job-class usage once it exists.

## Doctrine it carries

- [R1](../doctrine.md#r1-one-credential-one-place): failover never adds a second credential to a Job; each failover Job is a new
  Job with one credential. A Job on a run's resolved credential never fails over to another.
- [R3](../doctrine.md#r3-fenced-writes): a mark is bound to the write it describes (`marker`), so it never outlives a
  rotation and a stale result never marks a newer write.
- [R2](../doctrine.md#r2-use-is-evidence-not-inference) (by design): usage would be read only from the attested answer (SY-DEC-029
  (6).2), as use evidence is; it is evidence for owners, not a security control.
- [R5](../doctrine.md#r5-work-is-never-discarded): **not held on this path.** A `capacity` result pushes nothing and reports the
  head the agent started from ([`_report`](../../../src/sortyard/services/worker.py#L1809)); commits the agent made in that
  Job are not pushed. SY-DEC-017 accepts the rebuild cost; the [doctrine page](../doctrine.md#r5-work-is-never-discarded)
  lists this exception.

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| A credential runs out | `capacity.state: exhausted` with `until` on listCredentials or listSubscriptions | "out of quota until ..." badge | — |
| Every credential of the kinds is out | stay in `waiting` with `need: model-capacity`, `until`, `kinds` on listItemRuns; an ask on listProjectAsks after the escalation | asks list | — |
| Exit 75 without a capacity line | failed result ([no capacity line](../../../src/sortyard/services/worker.py#L665)); push exits 1 ([L2099](../../../src/sortyard/services/worker.py#L2099)), the Job fails, and the observer ends the stay at once through `@ended` on the table's failure route ([`_observe`](../../../src/sortyard/lane/worker.py#L2144)), not at the stay's limit | item log | — |
| Reset not given or unreadable | `reset: null`, wait of 1 hour | — | — |
| Failover budget spent (16) or under 120 s left | `capacity` outcome with `kinds`, item waits | — | — |
| A run's resolved credential is out | item waits on `[kind]` even if other credentials are free | — | — |
| Agent's commits in a capacity Job | not pushed; next dispatch starts again | — | — |
| A limit hit with no warning | nothing shows before the agent reports it | — | FIX-CHECKLIST item open |

**Not verified (read from code, not run):** a run resolved to one credential that is marked
waits on its kind; [`capacity_back`](../../../src/sortyard/lane/worker.py#L2564) ends the wait when *any* credential of
that kind is usable, and the resolver ([`resolve`](../../../src/sortyard/credential_precedence.py#L300)) takes no capacity
input, so the next dispatch can resolve to the same marked credential and wait again.

## Built vs designed

**Built:** the capacity line and outcome (SORTYARD-258, Done; PR #59 as SORTYARD-260, Done);
per-credential marks and failover (SY-DEC-031); the model-capacity wait and escalation
(SY-DEC-017); capacity on the credential and subscription lists; agent stats per Job in traces.

**Designed only (SY-DEC-029, decision record, no code):**

| Board | Entry | State |
|---|---|---|
| SORTYARD-308 | `sy-budget-api`: budget records | Backlog |
| SORTYARD-309 | `sy-budget-need`: the budget need and pre-dispatch gate | Backlog |
| SORTYARD-310 | `sy-usage-capture`: usage record, price table, parser boundary | Backlog |
| SORTYARD-311 | `sy-usage-api`: usage totals through the API | Backlog |
| SORTYARD-312 | `sy-usage-identity`: attribution to principal and acting identity | Backlog |
| SORTYARD-313 | `sy-console-usage`: console usage and budgets | Backlog |
| SORTYARD-337 | `sy-provider-kinds`: gateways measure usage in one place | Backlog |
| SORTYARD-336 | `sy-harness-adapters`: usage reported in one shape | Backlog |

Cancelled: SORTYARD-263 (a Claude limit reruns the stage on Codex). Nothing anywhere predicts a
limit or warns before one; that is in no decision record yet.

## Standing alone

Alone, this subsystem is a quota governor for a pool of model accounts. It needs from outside:
a pool that names each credential and a marker that changes on every write; a worker that
reports "out until T" from an attested channel; and a workflow engine with by-need waits and a
place to ask a person. It could expose: per-credential exhaustion with automatic expiry,
in-place failover with a bounded count, a single wait until the first account returns, and one
escalation per episode. With SY-DEC-029 built it would also expose usage totals by scope and
period, a list-price equivalent for subscriptions, and a pre-dispatch budget gate. It needs no
access to any credential value.
