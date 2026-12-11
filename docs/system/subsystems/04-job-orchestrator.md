# Job orchestrator

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [2. Orchestration](../components/02-orchestration.md)
**State:** partial. One durable Temporal workflow per item, lane slots, ranking and an observer
loop are built; there are no job definitions, triggers, schedules, drain or steering
(SORTYARD-334, -290, -301, all Backlog).

The job orchestrator decides when an item's next piece of work runs and keeps it running across
restarts. Each admitted item gets one workflow on the `sortyard-engine` Temporal server. The
workflow walks the item's pinned state table one stay at a time: it records the transition,
calls the state's owner under the stay's limit, then waits for an outcome signal or the limit,
and applies the table's default when the limit passes. A scheduler hands out lane slots; an
observer loop polls every open stay for its outcome, because Sortyard has no webhooks. Terms:
[stay, dispatch, owner, observer, engine](../concepts.md#running-and-evidence),
[workflow, state](../concepts.md#the-workflow).

## Boundary

Inside:

- the engine boundary package [`src/sortyard/engine/`](../../../src/sortyard/engine/__init__.py) (the only
  code that imports the Temporal SDK) and the engine server in the chart
  ([`templates/engine.yaml`](../../../charts/sortyard/templates/engine.yaml), [`engine/setup.sh`](../../../charts/sortyard/engine/setup.sh));
- the generic item workflow and its three steps ([`kernel/item.py`](../../../src/sortyard/kernel/item.py#L644));
- the scheduler, owner of `admitted` ([`kernel/scheduler.py`](../../../src/sortyard/kernel/scheduler.py#L152));
- the observer loop ([`kernel/observer.py`](../../../src/sortyard/kernel/observer.py#L32));
- the kernel service that runs all of these in one process
  ([`services/kernel.py`](../../../src/sortyard/services/kernel.py#L451)) and its Deployment
  ([`templates/kernel.yaml`](../../../charts/sortyard/templates/kernel.yaml#L122));
- the projection of each transition into Postgres (`record_item_transition`, migrations 0003, 0004, 0015).

Outside:

- what the states, outcomes, limits and defaults are (the state table) and the decision policy:
  [workflow management](05-workflow-management.md);
- running a build, fix or review: [harness runner](03-harness-runner.md);
- admission, the item record, its asks and person answers as API objects: [task tracker](08-task-tracker.md);
- needs, probes and the planning stage's environment checks: [environment and workspace](13-environment-and-workspace.md);
- CI and merge observation on GitHub (the `ci-adapter` and `merge-adapter` owners):
  [notifications and connectors](07-notifications-and-connectors.md);
- versioning and pinning of the table: [definitions registry](12-definitions-registry.md);
- spend limits: [budget and capacity](11-budget-and-capacity.md) (the scheduler does not read spend);
- the ledger and audit as records: [identity, policy and audit](09-identity-policy-audit.md);
- Postgres, the cluster, tracing: [infrastructure integrations](14-infrastructure-integrations.md).

## Abstractions it provides

### The engine boundary (four primitives)

| Primitive | Promise | Code |
|---|---|---|
| Start a workflow | Runs a registered function under an id, once (a used id raises `ValueError`); recorded without a worker. | [`Engine.start`](../../../src/sortyard/engine/_temporal.py#L360) |
| Durable timer | A wait whose deadline is the engine's, surviving any worker. | [`Context.timer`](../../../src/sortyard/engine/_temporal.py#L93) |
| Signal from outside | Delivered and buffered whether or not a worker runs; read in arrival order. | [`Engine.signal`](../../../src/sortyard/engine/_temporal.py#L378), [`wait_signal`](../../../src/sortyard/engine/_temporal.py#L96) |
| Retried, recorded step | Rerun when it raises or its worker dies (10 s heartbeat), never again once finished; optionally bounded by a durable `limit` that raises `LimitPassed`. | [`_WorkflowContext.step`](../../../src/sortyard/engine/_temporal.py#L202), [`DEAD_WORKER_AFTER`](../../../src/sortyard/engine/_temporal.py#L43) |

Failures cross as `StepFailed`, `LimitPassed`, `WorkflowFailed`, `WorkflowNotFound`,
`EngineUnavailable`. [`Engine.recorded`](../../../src/sortyard/engine/_temporal.py#L391) reads where a
workflow stands from history. [`BlockingEngine`](../../../src/sortyard/engine/blocking.py#L20) gives the API's
request threads the same calls. Design of record: [`workflow-engine.md`](../../decisions/workflow-engine.md) (SY-DEC-007).

### The item lifecycle contract

| Contract | Promise | Code |
|---|---|---|
| One workflow per item | id `item:<len>:<tenant>:<item>`; the table is fixed at start for the item's life. | [`workflow_id`](../../../src/sortyard/kernel/item.py#L108), [`start_item`](../../../src/sortyard/kernel/item.py#L170) |
| Owner registration | The kernel refuses to start if any owner the table names has no function. | [`register`](../../../src/sortyard/kernel/item.py#L117) |
| Owner call | Each stay's owner is called once with tenant, item, state, dispatch, attempt, cause, action, detail and what is left of the limit; it answers an outcome now or later. | [`OWNER_STEP` call](../../../src/sortyard/kernel/item.py#L947) |
| Outcome signal | An outcome for another state or an earlier dispatch is ignored; one the state does not know waits out the limit; one from an ended Job ends the stay. | [`send_outcome`](../../../src/sortyard/kernel/item.py#L209), [`_Inputs.next`](../../../src/sortyard/kernel/item.py#L595) |
| Change request | A person's request is a question put to the decision state, applied once; "carry on" resumes the interrupted stay with the same dispatch and deadline. | [`send_request`](../../../src/sortyard/kernel/item.py#L240) |
| Every transition persisted first | The record step must succeed before the item moves on. | [`RECORD_STEP` call](../../../src/sortyard/kernel/item.py#L740) |
| Slot grant | `dispatched` only for the top-ranked ready item of a lane with a free slot. | [`Scheduler.__call__`](../../../src/sortyard/kernel/scheduler.py#L158) |

### Served API operations that start, steer or read it

| Operation | What it does here |
|---|---|
| [admitItem](../../../spec/openapi.json#L16730) | Writes the item, spec and links, then starts its workflow ([handler](../../../src/sortyard/api/handlers.py#L3617), [`start_item` call](../../../src/sortyard/api/handlers.py#L3855)). |
| [admitBacklogEntry](../../../spec/openapi.json#L19053) | Admits a backlog entry the same way. |
| [requestItemChange](../../../spec/openapi.json#L19248) | Signals a request to the workflow ([handler](../../../src/sortyard/api/handlers.py#L3045), [signal](../../../src/sortyard/api/handlers.py#L3083)); 503 `engine` when the engine does not answer, 409 `no_workflow` when it has ended. |
| [amendItem](../../../spec/openapi.json#L19411) | A new input version; the next Job reads the latest. |
| [getItem](../../../spec/openapi.json#L16956), [getItemTimeline](../../../spec/openapi.json#L17394), [listItemRuns](../../../spec/openapi.json#L17495) | The projection: state, stays, events. |
| [getProjectQueue](../../../spec/openapi.json#L15849), [getPickupPreview](../../../spec/openapi.json#L7674) | The queue and the scheduler's grant order as a read ([`ranking`](../../../src/sortyard/kernel/scheduler.py#L100), [`grant_order`](../../../src/sortyard/kernel/scheduler.py#L122)). |
| [listProjectAsks](../../../spec/openapi.json#L16024) | Escalated items' open questions. |

There is no served or design operation to pause, drain, cancel or schedule a workflow. The
older Task model's [claimTask](../../../spec/openapi.json#L2007) is served but the kernel does not use it;
the lane CRUD ([listLanes](../../../spec/openapi.json#L13550) and siblings) serves a lane document store
the kernel does not read (it reads lane files).

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| A durable workflow server with signals, timers and retried activities, storing to Postgres | Temporal `1.32.2` server pinned by digest ([`values.yaml`](../../../charts/sortyard/values.yaml#L102)), one replica, Postgres for persistence and visibility ([`engine.yaml`](../../../charts/sortyard/templates/engine.yaml#L193)); [infrastructure integrations](14-infrastructure-integrations.md) |
| A state table: states, owners, limits, defaults, next states | [Workflow management](05-workflow-management.md): `kernel/states.py`, shipped [`item_states.toml`](../../../src/sortyard/kernel/item_states.toml#L281) (version 9), pinned per item by the [definitions registry](12-definitions-registry.md) |
| A decision answer `{answer, reverse}` for a question | [Workflow management](05-workflow-management.md): `decide` in [`runtime.py`](../../../src/sortyard/lane/runtime.py#L650) |
| Owners for each state | [Harness runner](03-harness-runner.md) (`executor`, `reviewer`); [environment and workspace](13-environment-and-workspace.md) (`dependency-planner`, `capability-checker`, `need`); [connectors](07-notifications-and-connectors.md) (`ci-adapter`, `merge-adapter`); wired in [`runtime.build`](../../../src/sortyard/lane/runtime.py#L454) |
| Lane files: slots, projects, bases | [Environment and workspace](13-environment-and-workspace.md): [`Lane`](../../../src/sortyard/kernel/capabilities.py#L241) |
| A ledger that records each transition and escalation | [Identity, policy and audit](09-identity-policy-audit.md): `kernel/ledger.py`, called in [`record`](../../../src/sortyard/lane/runtime.py#L515) |

## Mechanics

### Data model

| Table | Migration | What it holds |
|---|---|---|
| `sortyard.item` | [0003](../../../charts/sortyard/migrations/0003_kernel_items.sql#L16) | current state, kind, owner, `sequence`, admission `position` |
| `sortyard.item_run` | [0003](../../../charts/sortyard/migrations/0003_kernel_items.sql#L43), columns added in [0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L49) | one row per stay: `dispatch`, `attempt`, `action`, `detail`, `deadline`; append-only |
| `sortyard.item_link` | [0003](../../../charts/sortyard/migrations/0003_kernel_items.sql#L64) | `blocked_by` links, the only queue order besides ranking |
| `sortyard.item_spec` | [0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L11) | lane, repository, base, needs, spec; write-once ([trigger](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L28)) |
| `sortyard.item_slot` | [0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L35) | one grant per item |
| `record_item_transition` | [0003](../../../charts/sortyard/migrations/0003_kernel_items.sql#L145), redefined [0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L105), [0015](../../../charts/sortyard/migrations/0015_keep_stay_detail.sql#L48) | item row, run rows and ledger Event in one statement |
| `count_in_stay` | [0015](../../../charts/sortyard/migrations/0015_keep_stay_detail.sql#L14) | a counter in the open stay's detail that survives a restart |

A direct `UPDATE` of an item's state columns is refused by trigger
([0003](../../../charts/sortyard/migrations/0003_kernel_items.sql#L77)). The engine keeps workflow history
for 7 days after a workflow ends ([`retention`](../../../charts/sortyard/values.yaml#L145)); the item rows and
the ledger are the lasting record. The engine's own two databases (`temporal`,
`temporal_visibility`) are made by the schema Job ([`setup.sh`](../../../charts/sortyard/engine/setup.sh#L59)).

### Dispatch numbering

Every pass of the loop increments `sequence`; a stay's dispatch is its sequence
([line 705](../../../src/sortyard/kernel/item.py#L705)), except a resumed stay, which keeps the dispatch and
deadline of the stay it resumes. A default's retry is a new stay with a new dispatch. Outcomes
carry the dispatch, so a late report from an earlier stay is ignored.

### The loop of one item

```mermaid
stateDiagram-v2
    [*] --> Enter
    Enter --> Record: sequence plus one
    Record --> End: terminal state
    Record --> Decide: decision state
    Record --> CallOwner: work, queue or need state
    Decide --> Enter: answer leads to next state
    CallOwner --> Wait: owner gave no outcome
    CallOwner --> Next: owner gave an outcome
    Wait --> Next: outcome signal for this dispatch
    Wait --> AtLimit: limit passed
    Wait --> Decide: person request
    AtLimit --> Enter: table default or retry
    Next --> Enter: state next of outcome
    End --> [*]
```

Code: [`item_workflow`](../../../src/sortyard/kernel/item.py#L644). Steps are registered at
[`register`](../../../src/sortyard/kernel/item.py#L117): owner and record retry until they succeed, the
decision step gets one attempt, each attempt has 60 s ([`STEP_TIMEOUT`](../../../src/sortyard/kernel/item.py#L100)).
A decision that would repeat the same answer to the same question, or that the table may not
answer itself, goes to the `on-repeat` answer (a person). From table version 8, the same work on
the same head is not dispatched twice: it goes to a decision with cause `no-progress`.

### Main path: a build stay

```mermaid
sequenceDiagram
    participant API as sortyard-api
    participant T as Temporal server
    participant WF as Item workflow
    participant S as Scheduler
    participant R as Record step
    participant X as Executor owner
    participant O as Observer
    API->>T: start item workflow
    T->>WF: run on kernel worker
    WF->>R: record admitted
    WF->>S: owner step scheduler
    S-->>WF: no reply while ranked behind
    O->>S: look again each pass
    S-->>O: dispatched
    O->>T: signal outcome dispatched
    WF->>R: record building
    WF->>X: owner step launch Job, limit left
    X-->>WF: no outcome yet
    O->>X: look at Job
    X-->>O: built, head
    O->>T: signal outcome with dispatch
    T->>WF: outcome
    WF->>R: record checking
```

### Scheduling

- **Ready:** in a queue state (or admitted with no state yet, within 120 s,
  [`FIRST_RECORD_WINDOW`](../../../src/sortyard/kernel/scheduler.py#L56)), no grant, every blocker merged under
  its own pinned table ([`_ready`](../../../src/sortyard/kernel/scheduler.py#L62)).
- **Rank:** the item the most others wait on first (held-first, SY-DEC-040), then admission
  position. Only the top-ranked item is granted, under `pg_advisory_xact_lock('lane:<name>')`
  ([line 169](../../../src/sortyard/kernel/scheduler.py#L169)).
- **Free slots:** `slots` in the lane file less grants of items not ended
  ([`free_slots`](../../../src/sortyard/kernel/scheduler.py#L90)). States marked `slot = "release"` (planning,
  waiting, escalated) give the slot back in the record step ([`record`](../../../src/sortyard/lane/runtime.py#L515)).

### The observer

One pass reads every open stay (`queue`, `work`, `need` kinds, [`OPEN_KINDS`](../../../src/sortyard/kernel/store.py#L33);
[`open_stays`](../../../src/sortyard/kernel/store.py#L263)) in admission order, calls the owner's look in a
thread, and signals any outcome with the stay's dispatch ([`Observer.look`](../../../src/sortyard/kernel/observer.py#L38)).
It keeps no state; one item's failure is logged and the pass goes on. Interval 15 s
(`SORTYARD_OBSERVER_INTERVAL_SECONDS`, [`values.yaml`](../../../charts/sortyard/values.yaml#L240)). Each look is
guarded: it runs only if the item is still in that state ([`current`](../../../src/sortyard/lane/runtime.py#L618)).

### The kernel process

[`serve`](../../../src/sortyard/services/kernel.py#L451) runs, as asyncio tasks in one process: the engine
worker (up to 32 concurrent steps, [`run_worker`](../../../src/sortyard/engine/_temporal.py#L458)), the
observer, the trace exporter, the withdrawn-pull closer, the findings filer, the log collector,
the Claude sign-in launcher and credential upkeep. If any task ends, the process exits 1. The
Deployment is one replica with `Recreate` ([`kernel.yaml`](../../../charts/sortyard/templates/kernel.yaml#L134)),
so only one observer looks at a time. Required settings are listed in
[`REQUIRED`](../../../src/sortyard/services/kernel.py#L124); a missing one exits 2.

## Intended use

- **The API** starts a workflow on admission and signals requests; nothing else writes item state.
- **Owners** (harness runner, planner and preflight, CI and merge adapters) are called by it and
  report through it.
- **Operators and lead agents** read the projection (getItem, timeline, runs, queue, pickup
  preview) and answer stops with requestItemChange.
- **The owner** sets lane slots and the state table, which it obeys but does not define.

## Doctrine it carries

- [R4](../doctrine.md#r4-collect-before-delete): a merged or withdrawn item's end is recorded only
  after every Job is collected; the record step retries with no give-up and escalates once past
  900 s ([`record`](../../../src/sortyard/lane/runtime.py#L515)).
- [R6](../doctrine.md#r6-real-time): every owner call carries the stay's deadline and what is left
  of it; limits are engine timers, not process memory.
- [R7](../doctrine.md#r7-reviewer-text-stays-with-its-item) and [R8](../doctrine.md#r8-findings-are-data):
  findings travel only in the item's own workflow detail and history; the pickup preview reads
  open stays as keys only, never their detail ([`_OPEN_STAY_KEYS`](../../../src/sortyard/kernel/store.py#L52)).
- [R9](../doctrine.md#r9-no-finding-is-dropped): a person's answer carries the handed findings on
  (`carry`), never drops them ([decision branch](../../../src/sortyard/kernel/item.py#L813)).

## Failure modes and how they show

The console reads the same API; how it renders each case is **Not verified**. Nothing is
written to the Plane board.

| Failure | API | Board |
|---|---|---|
| Engine unreachable when a person answers | requestItemChange 503, reason `engine` | none |
| Workflow already ended | requestItemChange 409, `no_workflow` | none |
| Kernel pod down | items stay in their state; stays' limits are engine timers and fire when a worker returns; nothing is lost ([`kernel.yaml`](../../../charts/sortyard/templates/kernel.yaml#L1) header) | none |
| A table owner has no function at start | kernel refuses to start (`no owner registered for …`) | none |
| Owner step keeps failing | retried until the stay's limit; then cause `owner-failed` or `limit` and the table's default on the stay's run | none |
| Workflow code defect | workflow stays running, the engine retries the pass; `Recorded.defect` carries the error ([`Recorded`](../../../src/sortyard/engine/_temporal.py#L168)); no API field shows it: **Not verified** beyond the code | none |
| Admitted item never records a first state | it stops holding its lane after 120 s | none |
| Repeated decision or no progress | decision with source `repeat`/`escalation` or cause `no-progress`, then `escalated`; listProjectAsks | none |
| Blocker withdrawn | open question `blocker-withdrawn` in listProjectAsks ([`BLOCKER_WITHDRAWN`](../../../src/sortyard/kernel/asks.py#L39)); the dependent stays queued | none |

## Built vs designed

**Built:** everything in Mechanics. The server-side chart is built and runs on Pegasus per
[Operations](../operations.md#what-runs-on-pegasus).

**Known gaps:**

- The engine server runs without an authorizer or TLS (`TEMPORAL_ALLOW_NO_AUTH`,
  [`engine.yaml`](../../../charts/sortyard/templates/engine.yaml#L291)); anything in the cluster that reaches
  the Service can start and signal workflows ([`workflow-engine.md`](../../decisions/workflow-engine.md), "Gaps").
- One engine replica and one kernel replica; no standing test of a server restart.
- No drain or pause: SORTYARD-290 `sy-operator-drain` (Backlog).
- No budget gate before dispatch: SORTYARD-309 (Backlog), see [budget and capacity](11-budget-and-capacity.md).
- A kernel restart between Helm's ConfigMap and Deployment updates can pair a Job with the
  other release's worker: SORTYARD-291 (Backlog).
- Workers and charts install outside the item workflow (the estate follower):
  SORTYARD-293 `sy-install-as-merge` (Backlog).

**Designed only:**

- **Job definitions and triggers** (SORTYARD-334, Backlog; meta-harness
  `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`). A versioned job
  definition (workflow, job class, input schema, limits) and triggers that bind a source
  (schedule, external event, internal event, a person or the concierge) to it with a filter and
  an input mapping. Each trigger yields a run request, deduplicated by an idempotency key,
  audited and admitted against policy and budget. Rules per trigger: concurrency (allow, forbid,
  replace, a maximum), catch-up window, debounce, a budget. The note names Temporal schedules,
  signals and durable timers as the substrate, with Sortyard owning definitions, triggers,
  policy and audit. Today the only way to start a workflow is admission.
- **Steering in flight** (SORTYARD-301, Backlog; [`steering-in-flight.md`](../../decisions/steering-in-flight.md)):
  a steer appends data to the running Job's brief, recorded as an event, never an outcome.
- **Typed asks and non-blocking asks** (SORTYARD-340, Backlog): an answer's "delivered" (the
  workflow accepted the signal) and "picked up" (the next Job started with it) would be read
  from this subsystem.
- **A queue and claims API** for items: named in the platform vision's surface; no operation
  exists for items.

## Standing alone

By itself this subsystem is a **durable per-entity state machine runner**: give it a state
table and owner functions, and it runs one workflow per entity with recorded transitions,
limits, defaults, bounded decisions, person requests and a slot scheduler.

It would need from outside: a Temporal server (or any engine behind the four primitives: the
boundary is one package, [`_temporal.py`](../../../src/sortyard/engine/_temporal.py#L1)); a Postgres for the
projection and slots; a state table and decision policy source; owner functions that either
answer at once or can be polled; something that writes entities and starts their workflows.

It could expose: start, signal (outcome and request), the recorded projection, the queue
ranking. The parts tied to Sortyard's delivery work are in the loop itself: review/verify
bookkeeping, fix history, no-progress rules and `@asked`/`@fix` targets
([`item_workflow`](../../../src/sortyard/kernel/item.py#L644)) assume build, check, review and fix
states. A general job orchestrator for non-code work (SORTYARD-299) would need those moved into
table rules or owners.
