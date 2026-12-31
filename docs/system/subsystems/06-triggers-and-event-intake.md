# Triggers and event intake

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [17. Connectors and events](../components/17-connectors-and-events.md) (part), [18. Definitions registry](../components/18-definitions-registry.md) (part), [4. Synthetics](../components/04-synthetics.md) (red-main), [9. API control plane](../components/09-api-control-plane.md) (admission).
**State:** partial. Work starts only through admission; there is no trigger, schedule, webhook or event bus. The trigger model is designed only (SORTYARD-334, Backlog).

This subsystem answers "what starts work, and how does the system learn that outside work
finished?". Today there are exactly three starters, all of which end in the same API call
(`admitItem`) or the backlog's admission (`admitBacklogEntry`): a person or agent calling the
API, the red-main observer, and the findings filer (which only files backlog entries; a person
still admits them). Outside results (CI, merges, Job ends) are learned by polling, not by events.
The owner's 2026-12-11 roadmap note designs a single path instead: a **trigger** binds a source
(a schedule, an external or internal event, or a person) to a **job definition**, and produces a
**run request**.

## Boundary

Inside:

- The entry points that create work: [`admitItem`](../../../spec/openapi.json#L16730) and
  [`admitBacklogEntry`](../../../spec/openapi.json#L19053) as *starters* (their checks belong to
  the task tracker), the red-main observer ([`services/red_main.py`](../../../src/sortyard/services/red_main.py)),
  the findings filer ([`services/findings_filed.py`](../../../src/sortyard/services/findings_filed.py)).
- Event intake for running items: the kernel's observer loop
  ([`kernel/observer.py`](../../../src/sortyard/kernel/observer.py)) and the input signal it sends
  ([`kernel/item.py`](../../../src/sortyard/kernel/item.py#L209)).
- The designed trigger model (SORTYARD-334) and its run-request contract.

Outside:

- What an admission checks, the queue and asks: [task tracker](08-task-tracker.md).
- Running the workflow, timers and signals: [job orchestrator](04-job-orchestrator.md).
- Reading GitHub, CI and the status page, and any future connector: [notifications and connectors](07-notifications-and-connectors.md).
- Versioned job definitions and pins: [definitions registry](12-definitions-registry.md).
- Who may start what, and the audit of it: [identity, policy and audit](09-identity-policy-audit.md).
- Budget refusals for an event storm (designed): [budget and capacity](11-budget-and-capacity.md).

## Abstractions it provides

### Built

| Contract | What it promises | API and code |
|---|---|---|
| **Admit one item** | An item with a fixed id is admitted once. A repeat of the same admission answers 200 with the item as admitted, and starts nothing new (the engine refuses a second workflow under one id). | [`admitItem`](../../../spec/openapi.json#L16730), handler [`api/handlers.py`](../../../src/sortyard/api/handlers.py#L3617), shared [`admit`](../../../src/sortyard/api/handlers.py#L3793); [`Engine.start`](../../../src/sortyard/engine/_temporal.py#L360) uses `REJECT_DUPLICATE` |
| **Admit a backlog entry** | An open entry becomes the item of the same id; an admitted entry answers the same item again; a dropped one is refused (409). | [`admitBacklogEntry`](../../../spec/openapi.json#L19053), [`api/handlers.py`](../../../src/sortyard/api/handlers.py#L4223) |
| **File a backlog entry** | An entry waits, ranked, for a person to admit it. | [`createBacklogEntry`](../../../spec/openapi.json#L18458), [`api/handlers.py`](../../../src/sortyard/api/handlers.py#L4087); CLI [`services/backlog.py`](../../../src/sortyard/services/backlog.py) |
| **Red default branch → one triage item** | For each watched lane repository and live workflow, a red run newer than `since` is answered by one item whose id is fixed by the run; a later red run is evidence on it; a green run before merge withdraws it. The verdict comes from the newest run of the workflow on the branch only: while that run is unfinished there is no verdict, and a run that finished neither red nor green gives way only to a red or green run of the same head commit; an older commit's run never speaks for the branch. | [`newest_verdict`](../../../src/sortyard/services/red_main.py#L194) (no verdict [L231](../../../src/sortyard/services/red_main.py#L231), same head [L233](../../../src/sortyard/services/red_main.py#L233)), [`services/red_main.py`](../../../src/sortyard/services/red_main.py#L436) (`Observer`), [`item_id`](../../../src/sortyard/services/red_main.py#L362), [`admission`](../../../src/sortyard/services/red_main.py#L368), [`workflow`](../../../src/sortyard/services/red_main.py#L520) |
| **Open findings of a merged item → backlog entries** | Each finding an item merged with open is filed once, as references only, at the bottom of its project's backlog. | [`FindingFiler`](../../../src/sortyard/services/findings_filed.py#L332), [`file`](../../../src/sortyard/services/findings_filed.py#L361) |
| **Outside outcome → the item's workflow** | Each pass reads every open stay and asks its owner for an outcome; one found is signalled with the stay's dispatch number, so a late one is ignored. Sending twice applies once. | [`Observer`](../../../src/sortyard/kernel/observer.py#L32), [`run_pass`](../../../src/sortyard/kernel/observer.py#L58), [`send_outcome`](../../../src/sortyard/kernel/item.py#L209) on signal `sortyard.item.input` ([L96](../../../src/sortyard/kernel/item.py#L96)) |
| **A person's request → the item** | A request becomes a signal; the workflow takes it at its decision state. | [`requestItemChange`](../../../spec/openapi.json#L19248), [`api/handlers.py`](../../../src/sortyard/api/handlers.py#L3045), [`send_request`](../../../src/sortyard/kernel/item.py#L240) |
| **A sensor's finding** | A `sensor` or `conductor` token files an open alert in its own project. Nothing reads alerts back today (`listAlerts` is design, not served). | [`createAlert`](../../../spec/openapi.json#L6284), [`api/handlers.py`](../../../src/sortyard/api/handlers.py#L1044), permission [`api/permissions.py`](../../../src/sortyard/api/permissions.py#L374) |

### Designed only

| Contract | Source | State |
|---|---|---|
| **Job definition**: workflow (DAG with gates), job class (harness, environment, provider), input schema, limits (time, budget, concurrency) | meta-harness `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`, "The core" | SORTYARD-334, Backlog |
| **Trigger**: one source bound to one job definition, with a filter and an input mapping. Sources: schedule (cron or interval); external event (push, PR, CI result, webhook, chat message, tracker change); internal event (a job finished, a queue went quiet, a budget threshold); a person or the concierge through the API | same | SORTYARD-334, Backlog |
| **Run request**: the only thing a trigger produces; deduplicated by an idempotency key, audited (what triggered it, on whose behalf), admitted against policy and budget | same | SORTYARD-334, Backlog |
| **Trigger rules**: concurrency per definition (allow, forbid, replace; max active), catch-up window for missed ticks (backfill only on request), debounce and dedup, a budget per trigger | same | SORTYARD-334, Backlog |
| **Project graph triggers** on job states (`[[triggers]] when = {type, enters} admit = {...}`) | [DECISIONS.md SY-DEC-040](../../../DECISIONS.md#L3801) | Decided, not built |
| **Event read API** | [`listEvents`](../../../spec/openapi.json#L7127), [`streamEvents`](../../../spec/openapi.json#L7274), [`getEvent`](../../../spec/openapi.json#L7411) | design, not served (404) |
| **Grooming pass** with `trigger: scheduled \| agent \| on_demand` | [`createGroomingPass`](../../../spec/openapi.json#L5595), model [`GroomingPass`](../../../src/sortyard/models/_generated.py#L952) | design, not served |
| **Sensor runner** (out-of-band checks on a cron) | [`services/sensor_runner.py`](../../../src/sortyard/services/sensor_runner.py) is a stub that idles; `ExtensionSensor.schedule` is a cron string in the model ([`_generated.py`](../../../src/sortyard/models/_generated.py#L942)) | stub |

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| A durable workflow engine that starts a workflow once per id and delivers signals even with no worker running | [job orchestrator](04-job-orchestrator.md): [`Engine.start`](../../../src/sortyard/engine/_temporal.py#L360), [`Engine.signal`](../../../src/sortyard/engine/_temporal.py#L378). There is no schedule call in the engine port. |
| An admission gate that checks a spec, pins definitions and starts the item in one transaction | [task tracker](08-task-tracker.md): [`admit`](../../../src/sortyard/api/handlers.py#L3793), [`kernel/admission.py`](../../../src/sortyard/kernel/admission.py#L393) |
| A projection of open stays | [task tracker](08-task-tracker.md): [`Items.open_stays`](../../../src/sortyard/kernel/store.py#L264) |
| Per-owner "look" functions that read outside systems | [notifications and connectors](07-notifications-and-connectors.md): `CiAdapter`, `MergeAdapter` ([`lane/github.py`](../../../src/sortyard/lane/github.py#L730)), wired in [`lane/runtime.py`](../../../src/sortyard/lane/runtime.py#L211) |
| GitHub reads of default-branch workflow runs, per App | [notifications and connectors](07-notifications-and-connectors.md): `ActionsGitHub` ([`red_main.py`](../../../src/sortyard/services/red_main.py#L146)), [`Apps`](../../../src/sortyard/services/github_apps.py#L76) |
| A short-lived, break-glass operator identity naming an accountable human | [identity, policy and audit](09-identity-policy-audit.md): [`OperatorTokens`](../../../src/sortyard/services/red_main.py#L596) over `auth.issue_operator_token` |
| A decision policy that grants an operator's `withdraw` | [workflow management](05-workflow-management.md): the shipped `decision_policy.toml` (see the chart note at [`values.yaml`](../../../charts/sortyard/values.yaml#L247)) |
| Deployment of the observers | [infrastructure integrations](14-infrastructure-integrations.md): [`red-main.yaml`](../../../charts/sortyard/templates/red-main.yaml), the kernel Deployment |

## Mechanics

### Data model

No table belongs to this subsystem alone. What it writes and reads:

- `sortyard.item` and `sortyard.item_run` ([`0003_kernel_items.sql`](../../../charts/sortyard/migrations/0003_kernel_items.sql#L16), [L43](../../../charts/sortyard/migrations/0003_kernel_items.sql#L43)): admission writes the item; `open_stays` reads runs.
- `sortyard.backlog_entry` ([`0006_backlog_entries.sql`](../../../charts/sortyard/migrations/0006_backlog_entries.sql#L12)): the findings filer writes entries here.
- `sortyard.event` ([`0001_domain_and_ledger.sql`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L658)): the ledger. The filer's done-mark is a ledger Event `findings-filed` of kind `item_findings` ([`findings_filed.py`](../../../src/sortyard/services/findings_filed.py#L57)). Red-main's evidence and withdrawals are requests that show on the item's timeline.
- `sortyard.alert` ([`0001_domain_and_ledger.sql`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L75)): `createAlert` inserts here.

The red-main observer keeps no table. Its deduplication key `(repository, workflow)` lives in
the item's `spec.incident`, read back through `getProjectQueue` and `getItem`; item ids are
`red-main-<sha256(repository, workflow)[:12]>-<run id>`
([`item_id`](../../../src/sortyard/services/red_main.py#L362)). What it holds in memory (requests
sent, branch heads seen for the 300 s grace, [`HEAD_GRACE_SECONDS`](../../../src/sortyard/services/red_main.py#L113)) only saves repeats.

### Every loop that takes in outside state

All are polls. The kernel service starts its loops in [`serve`](../../../src/sortyard/services/kernel.py#L451), each paced by `SORTYARD_OBSERVER_INTERVAL_SECONDS` (default 15, chart [`kernel.observerIntervalSeconds`](../../../charts/sortyard/values.yaml#L240)).

| Loop | Process | What it reads | What it produces |
|---|---|---|---|
| observer | `sortyard-kernel` | open stays; GitHub checks and pulls; Job status; githubstatus.com | outcome signals |
| findings-filed | `sortyard-kernel` | merged items' stays | backlog entries + ledger Event |
| withdrawn | `sortyard-kernel` | withdrawn items | closes their open pull request ([`PullCloser`](../../../src/sortyard/lane/withdrawn.py#L105)) |
| review-comment | `sortyard-kernel` | the stays of items that were reviewed | one comment on the item's pull request, edited after each review: counts, state and a console link, never a finding's words ([`ReviewCommenter`](../../../src/sortyard/services/review_comment.py)) |
| job-logs, traces | `sortyard-kernel` | Job pods, trace rows | kept logs, spans ([infrastructure](14-infrastructure-integrations.md)) |
| red-main | `sortyard-red-main` | default-branch workflow runs | `admitItem`, `requestItemChange` |
| feeder | `sortyard-feeder` | a fed lane with a free slot (I127) | `admitBacklogEntry` |

The red-main pass interval is `SORTYARD_RED_MAIN_INTERVAL_SECONDS`, default 60 in code
([`build`](../../../src/sortyard/services/red_main.py#L643)) and chart ([`redMain.intervalSeconds`](../../../charts/sortyard/values.yaml#L353)). The estate's value (operations says every 30 s) is **Not verified** here.

### Main path: a red default branch becomes one item

```mermaid
sequenceDiagram
    participant RM as sortyard-red-main
    participant GH as GitHub API
    participant API as sortyard-api
    participant ENG as sortyard-engine
    participant K as sortyard-kernel
    RM->>API: getProjectQueue and getItem for open red-main items
    RM->>GH: token as the repository's App, actions read and contents read
    RM->>GH: default branch head and live workflows
    RM->>GH: runs per workflow on push, schedule or workflow_dispatch
    RM->>RM: verdict from the newest run only, red or green on that run's head
    alt newest run unfinished, or no red or green run on its head
        RM->>RM: no verdict this pass, nothing admitted or answered
    else red, newer than since, no open item, head settled
        RM->>API: admitItem with id fixed by the run
        API->>ENG: start item workflow, id item tenant item
        API-->>RM: 201 admitted, or 200 known
    else red again, another run
        RM->>API: requestItemChange answer resume, reason names the run
    else green after the failure
        RM->>API: requestItemChange answer withdraw
    end
    loop every observer interval
        K->>K: read open stays
        K->>GH: owner look, checks or merge state
        K->>ENG: signal sortyard.item.input with outcome and dispatch
    end
```

### The observer's contract with the workflow

1. [`Observer.run_pass`](../../../src/sortyard/kernel/observer.py#L58) reads every open stay; for each, the look of its owner runs in a thread.
2. A reply with a string `outcome` is sent with [`send_outcome`](../../../src/sortyard/kernel/item.py#L209), carrying `state`, `dispatch` and, for a Job that ended, `job_ended`.
3. The workflow ignores an outcome for another state or an earlier dispatch. A workflow that has ended (`WorkflowNotFound`) is skipped ([L54](../../../src/sortyard/kernel/observer.py#L54)).
4. One look that raises is logged; the pass goes on ([L64](../../../src/sortyard/kernel/observer.py#L64)).

The chart runs one kernel replica with `Recreate` ([`kernel.yaml`](../../../charts/sortyard/templates/kernel.yaml#L134)) so two observers do not double the outside calls; correctness does not depend on it.

### The designed trigger model on Temporal

The roadmap note names the substrate: `sortyard-engine` is a Temporal server, and "Temporal
schedules (overlap policy, catch-up window), signals (steering, SY-301) and durable timers can
carry the mechanics". Mapped onto what exists:

| Trigger rule | Temporal mechanism it would use | Present in the engine port today |
|---|---|---|
| Schedule source (cron or interval) | a Temporal Schedule per trigger, whose action starts a workflow | no: [`Engine`](../../../src/sortyard/engine/_temporal.py#L336) offers `start`, `signal`, `result`, `recorded`, `run_worker` only |
| Concurrency allow / forbid / replace | Schedule overlap policy (allow all, skip, terminate or cancel the other) | no |
| Catch-up window; backfill only on request | Schedule catch-up window; an explicit backfill call | no |
| Dedup by idempotency key | workflow id reuse policy: one id per run request (today `REJECT_DUPLICATE`, [L373](../../../src/sortyard/engine/_temporal.py#L373)) | yes, for items |
| External event into a running job | a signal (today `sortyard.item.input`) | yes |
| Debounce ("ten pushes make one run") | a debounce workflow per trigger: signals plus a durable timer, then one start | timers and signals yes; no such workflow |
| Budget per trigger | an admission check before start ([budget](11-budget-and-capacity.md)) | no |

```mermaid
flowchart LR
    S1["schedule"] --> T["trigger: filter and input mapping"]
    S2["external event via connector"] --> T
    S3["internal event: job ended, queue quiet"] --> T
    S4["person or concierge via API"] --> T
    T --> R["run request with idempotency key"]
    R --> P{"policy and budget"}
    P -- admitted --> J["job definition version pinned, workflow started"]
    P -- refused --> X["refusal with reason, audited"]
```

**A tension to resolve in design.** SY-DEC-040 (owner-only amendments) says "The cron cut
stands. A graph trigger fires on a job's state, never on a clock. Recurrence stays outside the
product and enters through the API" ([DECISIONS.md](../../../DECISIONS.md#L3490)). The 2026-12-11
roadmap note puts schedules inside the product as one trigger source. SORTYARD-334's design has
to amend SY-DEC-040 or keep schedules outside, calling the API.

## Intended use

- **Owner and lead:** admit work by `admitItem` or by admitting a backlog entry (`sortyard-backlog admit`); see [operations](../operations.md#filing-and-admitting-work).
- **Agents with the `grooming-agent` or `filer` role:** file backlog entries; a grooming agent may also call `admitItem` ([served ops roles](../../../src/sortyard/api/permissions.py#L137)).
- **Operators of a lane:** enable red-main for that lane with a role binding and an accountable human (`onBehalfOf`).
- **The kernel:** learns CI and merge results only through the observer.
- **Designed:** recurring job families (upkeep, watchers, chores) as definitions with schedule triggers; the concierge as one more trigger source.

## Doctrine it carries

- [R7](../doctrine.md#r7-reviewer-text-stays-with-its-item) and [R8](../doctrine.md#r8-findings-are-data): a filed finding holds references only, never reviewer text ([`findings_filed.py`](../../../src/sortyard/services/findings_filed.py#L21)).
- [R9](../doctrine.md#r9-no-finding-is-dropped): findings an item merged with open are filed, not left on the item.
- The red-main item spec forbids weakening the workflow, its triggers or its tests ([`admission`](../../../src/sortyard/services/red_main.py#L372)), in line with [R10](../doctrine.md#r10-the-agent-cant-change-what-judges-it).

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| Engine down at admission | `admitItem` 503, reason `engine`; the item is not kept ([`admit`](../../../src/sortyard/api/handlers.py#L3866)) | **Not verified** | no |
| API runs without a kernel | `admitItem` 503, reason `engine` | **Not verified** | no |
| Red-main admission refused (bad lane, spec) | the refusal status; red-main logs `refused` with the detail | no | no |
| Red-main withdraw not granted (binding not operator) | request on the timeline; red-main logs `not-withdrawn` every pass | timeline | no |
| GitHub or API unreadable for one repository | none; red-main logs `unread` and goes on | no | no |
| Watch file wrong (missing `on-behalf-of`, unknown lane, repo in two lanes) | none; `sortyard-red-main` exits 2 at start | no | no |
| Observer look raises | none; kernel log `observing … failed`; next pass retries | the item sits in its state | no |
| Projection unreadable | none; `observer pass failed`, retried next pass | no | no |
| Findings filer cannot write | none; that item is left to the next pass | no new backlog entry | no |
| Outside result never polled (kernel down) | stays open until the state's limit and default apply | item stays in state | no |

## Built vs designed

Built:

- Admission as the only starter (`admitItem`, `admitBacklogEntry`), idempotent by item id.
- Red-main observer (SORTYARD-204, Done), outside the kernel per [SY-DEC-014](../../../DECISIONS.md#L550).
- Findings filer (sy-review-findings-filed) in the kernel service.
- Poll-based intake of outside results (observer, 15 s); `createAlert` as a write-only sensor intake.

Designed only:

- **SORTYARD-334** `sy-job-definitions-triggers` (Backlog): job definitions, triggers, run requests, trigger rules.
- **SORTYARD-335** `sy-connector-registry` (Backlog): inbound connectors feed triggers; designed together with 334.
- Event read API `listEvents`, `streamEvents`, `getEvent`: design, not served.
- SY-DEC-040 project graph triggers on job states: decided, not built.
- Sensor runner and grooming passes: stub and design.
- **SORTYARD-301** `sy-rpc-steer-in-flight` (Backlog): signals into running jobs.
- No webhook receiver; the code says so in [`kernel/observer.py`](../../../src/sortyard/kernel/observer.py#L3) and [`lane/github.py`](../../../src/sortyard/lane/github.py#L32).

## Standing alone

As a separate service, the intake would need from outside: a workflow engine with start-once
ids, signals, timers and schedules; an admission endpoint that checks policy and budget and
audits the caller; a definitions store to resolve a trigger's job definition and pin it; and
connectors that deliver verified events. It could expose: trigger CRUD bound to definition
versions, a run-request endpoint with an idempotency key, and a read of what each trigger
fired and why. Red-main already has this shape: an API client with no state of its own,
deduplicating through ids derived from the event.
