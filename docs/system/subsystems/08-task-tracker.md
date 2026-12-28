# Task tracker: items, lanes, asks

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [9. API control plane](../components/09-api-control-plane.md) (part), [12. Planner](../components/12-planner.md) (part)
**State:** built for backlog entries, items, the queue, open asks and person answers; the console's Inbox answers them; typed asks (SORTYARD-340) are designed only.

Sortyard's own record of work. A **backlog entry** is a spec written down but not admitted. An
**item** is admitted work that one durable workflow runs to an end. **Lanes** say where items
may run; they are files, not records. An **ask** is an item that waits on a person, listed with
the answers it takes; a person answers with one API call. This page covers how those records are
kept, ordered, read and changed. It is not the human task list: Sortyard's own development is
tracked on the Plane board SORTYARD, which the owner made the task list of record again on
2026-12-09 (SORTYARD-333, Todo; see [Where the truth lives](../README.md#where-the-truth-lives)).
Terms: [backlog entry, item, admission, lane, blocked-by link](../concepts.md#work), [escalation
and ask (open question)](../concepts.md#the-workflow).

## Boundary

**Inside:**

- backlog entries: create, read, update, rank, drop, admit;
- the item record as admitted (`item`, `item_spec`, `item_link`) and its amendments
  (`item_input`);
- the reads of work: project picker, item list, queue, pickup preview, timeline;
- the open asks list and the person-answer path (`requestItemChange`), up to the signal;
- the older document API for Tasks, Decisions and Lanes (§3.3/§3.4), still served.

**Outside:**

| Thing | Owner |
|---|---|
| What state an item is in, its limits, the decision policy that answers stops | [05 Workflow management](05-workflow-management.md) |
| Running the item's workflow, timers, delivering the answer signal | [04 Job orchestrator](04-job-orchestrator.md) |
| Who the caller is, roles, project scope, the audit entry each write leaves | [09 Identity, policy and audit](09-identity-policy-audit.md) |
| The definitions an item pins at admission (state table, policy, versions) | [12 Definitions registry](12-definitions-registry.md) |
| Probing a lane's needs during `planning`; the worker image a lane names | [13 Environment and workspace](13-environment-and-workspace.md) |
| Mounting lane files into the API and kernel pods | [14 Infrastructure integrations](14-infrastructure-integrations.md) |
| Findings, their redaction, and filing a merged item's open findings as backlog entries | [10 Evidence and doctrine](10-evidence-and-doctrine.md) |
| Rendering items, backlog and asks in the console | [15 Console, concierge and views](15-console-concierge-views.md) |
| Telling a person an ask is waiting (email, chat) | [07 Notifications and connectors](07-notifications-and-connectors.md) (designed) |
| Starting items from schedules or events | [06 Triggers and event intake](06-triggers-and-event-intake.md) (designed) |

## Abstractions it provides

### 1. The backlog: a ranked list per project

Promise: an entry's id is the id its item will be admitted under; open entries of a project are
totally ordered by `rank`; every write leaves an audit entry and a ledger event; a dropped entry
is never admitted. The CLI `sortyard-backlog` is an ordinary API client
([`services/backlog.py`](../../../src/sortyard/services/backlog.py#L1)).

| Operation | Roles | Handler | Behaviour |
|---|---|---|---|
| [listBacklog](../../../spec/openapi.json#L16616) | admin operator viewer filer conductor grooming-agent | [`list_backlog`](../../../src/sortyard/api/handlers.py#L4061) | open entries first in rank order, then the rest; paged |
| [createBacklogEntry](../../../spec/openapi.json#L18458) | admin operator filer grooming-agent | [`create_backlog_entry`](../../../src/sortyard/api/handlers.py#L4088) | goes to the bottom; same id and same body answers 200; other body 409 `different`; an item already under the id 409 `item_exists` |
| [getBacklogEntry](../../../spec/openapi.json#L18642) | as list | [`get_backlog_entry`](../../../src/sortyard/api/handlers.py#L4083) | with the item's id and state once admitted |
| [updateBacklogEntry](../../../spec/openapi.json#L18712) | admin operator | [`update_backlog_entry`](../../../src/sortyard/api/handlers.py#L4175) | open entries only (409 `state`); id, project, rank, state are not editable (409 `managed_field`) |
| [rankBacklogEntry](../../../spec/openapi.json#L18850) | admin operator | [`rank_backlog_entry`](../../../src/sortyard/api/handlers.py#L4191) | `{before: id}`, `{after: id}` or `{to: top\|bottom}` |
| [dropBacklogEntry](../../../spec/openapi.json#L18957) | admin operator | [`drop_backlog_entry`](../../../src/sortyard/api/handlers.py#L4209) | a reason is required |
| [admitBacklogEntry](../../../spec/openapi.json#L19053) | admin operator | [`admit_backlog_entry`](../../../src/sortyard/api/handlers.py#L4224) | admits through the same path as `admitItem`; lane, repository, base, risk tier, needs and scope may be given in the body; a refusal leaves the entry open; a retry on an admitted entry answers the stored item |

A grooming-agent token that names no project may not create entries (403 `project_scope`,
[handlers.py](../../../src/sortyard/api/handlers.py#L4106)).

### 2. Admission: the one way an item exists

[admitItem](../../../spec/openapi.json#L16730) (admin, operator, grooming-agent;
[`admit_item`](../../../src/sortyard/api/handlers.py#L3618)) and `admitBacklogEntry` both call
[`admit`](../../../src/sortyard/api/handlers.py#L3793), which runs the kernel's
[`admission.check`](../../../src/sortyard/kernel/admission.py#L315) and
[`admission.admit`](../../../src/sortyard/kernel/admission.py#L393), then starts the item's
workflow inside the same transaction. Promise: a refused item leaves no row; every reason comes
back at once (422, `reason_code: admission`, `reasons` list,
[`admit_under`](../../../src/sortyard/api/handlers.py#L3770)); the same id with the same content
answers 200 and starts nothing new; other content is 409 `different_item`; an ended item's id is
refused (`ended-item`). The full refusal table is on [component 12](../components/12-planner.md#the-admission-gate).
An item whose id is a filed finding's backlog entry must be admitted through that entry (422,
[`not_a_filed_reference`](../../../src/sortyard/api/handlers.py#L3589)).

### 3. Reads of work

| Operation | Handler | What it answers |
|---|---|---|
| [listItemProjects](../../../spec/openapi.json#L15718) | [`list_item_projects`](../../../src/sortyard/api/handlers.py#L1549) | projects with items, counts by state kind and how many open asks each has; the console's project picker |
| [listItems](../../../spec/openapi.json#L16195) | [`list_items`](../../../src/sortyard/api/handlers.py#L1516) | every item of a project, ended ones too, in creation order, paged, filter `state_kind` |
| [getProjectQueue](../../../spec/openapi.json#L15849) | [`get_project_queue`](../../../src/sortyard/api/handlers.py#L1245) | items not done, in link order ([`ledger.queue`](../../../src/sortyard/kernel/ledger.py#L277)) |
| [getPickupPreview](../../../spec/openapi.json#L7674) | [`get_pickup_preview`](../../../src/sortyard/api/handlers.py#L1362) | the next claims and a reason per queued item (`eligible`, `held-dependency`, `held-ended-blocker`, `lane-full`, `lane-not-run`) |
| [getItem](../../../spec/openapi.json#L16956) | [`get_item`](../../../src/sortyard/api/handlers.py#L2681) | one item with its open question; an audited read |
| [getItemTimeline](../../../spec/openapi.json#L17394) | [`get_item_timeline`](../../../src/sortyard/api/handlers.py#L1739) | the item's ledger events |

### 4. Open asks and person answers

[listProjectAsks](../../../spec/openapi.json#L16024) (admin operator viewer conductor
grooming-agent; [`list_project_asks`](../../../src/sortyard/api/handlers.py#L1252)) answers a
project's open asks from [`asks.open_asks`](../../../src/sortyard/kernel/asks.py#L182). Each ask
carries `item_id`, `title`, `state`, `reason`, `entered_at`, `asked` (who is asked), `held` and
`held_ids` (items of the project that wait on it, transitively), `blockers`, `deadline` (when its default
answer applies; null when none does), `stay_entered_at` (the item's stay it was read in), `stop_cause` (why
it stopped, where `cause` is only the limit whose answers it takes), and `cause` plus
`answers` from the item's pinned table ([`ask_questions`](../../../src/sortyard/api/handlers.py#L1477)).
Promise: ranked by `held` (most first), then by how long it has waited, then by id
([asks.py](../../../src/sortyard/kernel/asks.py#L218)).

[requestItemChange](../../../spec/openapi.json#L19248) (admin, operator;
[`request_item_change`](../../../src/sortyard/api/handlers.py#L3046)) is the answer. Promise: an
answer that does not fit the question's cause is refused before it is sent (422 `answer`,
[`answer_checked`](../../../src/sortyard/api/handlers.py#L3135)); an answer the pinned decision
policy does not grant to the caller's role is refused (403 `decision_policy`); under the
shipped default policy, closing a security or data-loss finding takes admin (an adopted policy
may grant it to an operator); `change-spec`, `re-scope` and
`relink` must bring the new spec, scope or links, which are written as a new input version
before the signal ([`answer_inputs`](../../../src/sortyard/api/handlers.py#L3248),
[`ANSWER_INPUTS`](../../../src/sortyard/api/handlers.py#L2826)); a `defer` admits a follow-up
item blocked by the original ([`admit_follow_up`](../../../src/sortyard/api/handlers.py#L2967));
the request is audited whether or not the workflow grants it. The answer is a 202: what the
workflow did is on the timeline.

### 5. Amending a queued item

[amendItem](../../../spec/openapi.json#L19411) (admin, operator;
[`amend_item`](../../../src/sortyard/api/handlers.py#L3367)) changes `spec`, `scope`,
`blocked_by` or `priority` ([`AMENDABLE`](../../../src/sortyard/api/handlers.py#L3286)) of an item
that has not started work. Promise: the item keeps its id and its place; each change is a
write-once input version with an event naming who changed what and the previous value
([`write_inputs`](../../../src/sortyard/api/handlers.py#L3460)); a link change that would make a
cycle is 422 `cycle`; an item in work is 409 `in_work` (it must be answered instead).

### 6. Scope of an item

[`kernel/scope.py`](../../../src/sortyard/kernel/scope.py#L1): an item names the repositories
and paths it may change; default its own repository
([`default`](../../../src/sortyard/kernel/scope.py#L22)). Admission checks a scope names only
the lane's repositories ([`reasons`](../../../src/sortyard/kernel/scope.py#L27)). A review
finding outside the scope is noticed, not worked
([`inside`](../../../src/sortyard/kernel/scope.py#L60)), except security and data-loss findings,
which are always inside ([`NEVER_OUTSIDE`](../../../src/sortyard/kernel/scope.py#L57)).

### 7. Lanes, two of them

- **Lane capability files** (the lanes that run). TOML files in `SORTYARD_LANES_DIR`, loaded at
  start by [`load_lanes`](../../../src/sortyard/services/api.py#L237) into
  [`Kernel.lanes`](../../../src/sortyard/api/handlers.py#L81); parsed by
  [`capabilities.load`](../../../src/sortyard/kernel/capabilities.py#L344) into a
  [`Lane`](../../../src/sortyard/kernel/capabilities.py#L241) (worker image, repositories,
  secrets, services, `slots`, `projects`, `bases`). The chart takes them as
  [`kernel.lanes`](../../../charts/sortyard/values.yaml#L246) and mounts them into the kernel and
  the API. A bad file or a duplicate lane name stops the service. No API writes them.
- **The §3.4 Lane document** ([listLanes](../../../spec/openapi.json#L13550),
  [createLane](../../../spec/openapi.json#L13640), [getLane](../../../spec/openapi.json#L13724),
  [updateLane](../../../spec/openapi.json#L13781), [deleteLane](../../../spec/openapi.json#L13846);
  handlers from [`list_lanes`](../../../src/sortyard/api/handlers.py#L812)). Served and audited,
  stored in `sortyard.lane`. A search of `src/sortyard` finds no reader of that table outside
  these handlers: admission, the scheduler and the console do not consult it.

### 8. The older Task and Decision model

Served from the Phase 1 conductor design: [listTasks](../../../spec/openapi.json#L1555),
[createTask](../../../spec/openapi.json#L1683), [claimTask](../../../spec/openapi.json#L2007),
[advanceTask](../../../spec/openapi.json#L2100), [handBackTask](../../../spec/openapi.json#L2197)
and the other Task transitions, [listDecisions](../../../spec/openapi.json#L3520),
[createDecision](../../../spec/openapi.json#L3618),
[answerDecision](../../../spec/openapi.json#L3782) (handlers from
[`list_tasks`](../../../src/sortyard/api/handlers.py#L415) to
[`answer_decision`](../../../src/sortyard/api/handlers.py#L771)). SY-DEC-039
([DESIGN.md §3.3b](../../../DESIGN.md#L115)) retires them for the kernel: a Task is the item's
spec inside its run, with no state of its own. A search of `src/sortyard/services`,
`src/sortyard/kernel` and `src/sortyard/lane` finds no reader of the `task` or `decision` tables.
Treat these operations as a separate, unused document store.

## Abstractions it depends on

| Contract | Provider today |
|---|---|
| A durable workflow per item that can be started once and signalled | [04 Job orchestrator](04-job-orchestrator.md): `Kernel.start_item` ([services/api.py](../../../src/sortyard/services/api.py#L286)), `req.signal_item` (engine `signal`, [services/api.py](../../../src/sortyard/services/api.py#L283)); `WorkflowNotFound` becomes 409 `no_workflow`, an engine that does not answer 503 `engine` |
| A state table and decision policy that say which answers fit a cause and who may give them | [05 Workflow management](05-workflow-management.md): `[states.decision.answers]` in [item_states.toml](../../../src/sortyard/kernel/item_states.toml#L438), [`policies.grants`](../../../src/sortyard/kernel/policy.py#L78) |
| An authenticated caller with a role, a project scope and two parties for every write | [09 Identity, policy and audit](09-identity-policy-audit.md): [`in_project_scope`](../../../src/sortyard/api/handlers.py#L206), [`store.record`](../../../src/sortyard/api/store.py#L454), [`store.audit`](../../../src/sortyard/api/store.py#L415) |
| Pinned definitions an admitted item runs under | [12 Definitions registry](12-definitions-registry.md): [`pin_for`](../../../src/sortyard/api/handlers.py#L3666) |
| Lane files present on disk at start | [14 Infrastructure integrations](14-infrastructure-integrations.md): the chart's lanes ConfigMap ([kernel.yaml](../../../charts/sortyard/templates/kernel.yaml#L35)) |
| Need probes after admission | [13 Environment and workspace](13-environment-and-workspace.md), through the `planning` state |
| Redacted findings to point a follow-up or filed entry at | [10 Evidence and doctrine](10-evidence-and-doctrine.md): [`findings_filed`](../../../src/sortyard/services/findings_filed.py#L1) |

## Mechanics

### Data model

| Table | Migration | Notes |
|---|---|---|
| `backlog_entry` | [0006](../../../charts/sortyard/migrations/0006_backlog_entries.sql#L12) | `state` open/admitted/dropped; `rank` double; `source` (`native` or an importer reference); `created_hash`; a dropped entry must carry `drop_reason` ([L42](../../../charts/sortyard/migrations/0006_backlog_entries.sql#L42)) |
| `item` | [0003](../../../charts/sortyard/migrations/0003_kernel_items.sql#L16) | `position` (creation order), `state`, `state_kind`, `owner`, `sequence`; the state is written only by the workflow's transition function |
| `item_link` | [0003](../../../charts/sortyard/migrations/0003_kernel_items.sql#L64) | `blocked_by`, the only ordering of the queue; no self-link |
| `item_spec` | [0004](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L11) | write-once (trigger [L28](../../../charts/sortyard/migrations/0004_lane_runtime.sql#L28)); `admitted_links` and `replaces` added by [0005](../../../charts/sortyard/migrations/0005_admission_identity.sql#L8); `scope` by [0025](../../../charts/sortyard/migrations/0025_item_scope.sql#L7) |
| `item_input` | [0022](../../../charts/sortyard/migrations/0022_item_inputs.sql#L12) | input versions 2 and up, write-once ([L28](../../../charts/sortyard/migrations/0022_item_inputs.sql#L28)); `amended_by` names the caller and role |
| `item_run` | [0003](../../../charts/sortyard/migrations/0003_kernel_items.sql#L43) | one row per stay; its `detail` holds the open question an ask reads |
| `task`, `decision`, `lane` | [0001](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L602), [L186](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L186), [L348](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L348) | the older document store; `doc` JSONB with generated columns |

Locks: backlog writes take a per-project advisory lock
([`backlog_lock`](../../../src/sortyard/api/handlers.py#L3936)); admission takes one per item id
and, for `replaces`, the tenant's link lock; `amendItem` takes the link lock and then the lane's
lock, which the scheduler holds while it grants a slot, so a grant and an amendment cannot
cross ([handlers.py](../../../src/sortyard/api/handlers.py#L3392)).

### Rank

A new entry gets the bottom rank; a move takes the midpoint of its new neighbours
([`rank_between`](../../../src/sortyard/api/handlers.py#L3978)). When neighbours are closer
than `1e-6` the project's open entries are renumbered in steps of 1024 first
([`place`](../../../src/sortyard/api/handlers.py#L3992)); the event records how many. Rank orders
open entries only. Once admitted, only links order an item.

### Backlog entry states

```mermaid
stateDiagram-v2
    [*] --> open: createBacklogEntry
    open --> open: updateBacklogEntry or rankBacklogEntry
    open --> admitted: admitBacklogEntry
    open --> dropped: dropBacklogEntry with reason
    admitted --> [*]
    dropped --> [*]
```

### What makes an ask

[`_OPEN`](../../../src/sortyard/kernel/asks.py#L121) is the union of four cases:

1. an item whose owner is `person` (state `escalated`), opened when the stay began;
2. an item waiting on its lane's model capacity after the lane runtime escalated it;
3. an ended item whose Job cleanup was refused past its limit;
4. a queued item with a direct blocker that ended withdrawn (cause `blocker-withdrawn`,
   [L39](../../../src/sortyard/kernel/asks.py#L39)); only a merge clears a link, so it would wait
   for ever. It is answered by `amendItem` (relink), a replacement admitted with `replaces`, or a
   withdraw.

`held` follows `blocked_by` links transitively across the workspace but names only items of the
ask's project ([`HELD_IN_PROJECT`](../../../src/sortyard/kernel/asks.py#L74)). `asked` is the
route `operator`, then also `admin` after two hours unanswered
([`ROUTE`, `REROUTE`](../../../src/sortyard/kernel/asks.py#L42), [`asked`](../../../src/sortyard/kernel/asks.py#L77)),
or the lane's resolver for a pipeline fault (`output-unavailable`,
[`resolver_of`](../../../src/sortyard/kernel/asks.py#L86)). `asked` is a label in the answer
only: nothing delivers it, and it does not change who may answer (the decision policy does).
An unanswered `escalated` stay goes back to `decision` after 24 hours with action `unanswered`
([item_states.toml](../../../src/sortyard/kernel/item_states.toml#L453)), and the shipped policy
answers that with `withdraw` ([decision_policy.toml](../../../src/sortyard/kernel/decision_policy.toml)).

### The main path

```mermaid
sequenceDiagram
    participant P as Person or lead agent
    participant API as API handlers
    participant K as kernel admission and asks
    participant DB as Postgres
    participant E as sortyard-engine
    P->>API: createBacklogEntry, rankBacklogEntry
    API->>DB: backlog_entry row, audit_log, event
    P->>API: admitBacklogEntry
    API->>K: admission.check and admit
    K->>DB: item, item_link, item_spec in the request transaction
    API->>DB: item_pin for a new item, on a connection of its own, committed at once
    API->>E: start_item, inside the request transaction
    alt engine does not answer
        API-->>P: 503 engine, request transaction rolled back, item_pin stays
    else started
        API->>DB: entry state admitted, audit_log, event
    end
    E->>DB: transitions, item_run stays
    Note over E,DB: a stop no rule answers goes to escalated
    P->>API: listProjectAsks
    API->>K: open_asks
    K-->>P: asks ranked by held items, with cause and answers
    P->>API: requestItemChange answer and reason
    alt the answer brings input
        API->>DB: item_input version, audit_log
        API->>DB: commit
        API->>E: signal INPUT_SIGNAL after commit
    else an ordinary answer
        API->>E: signal INPUT_SIGNAL inside the request transaction
        API->>DB: audit_log, then commit
    end
    API-->>P: 202 with request id
    E->>DB: the item moves on, visible on getItemTimeline
```

### The older Task state machine

Kept for reference; nothing in the kernel drives it. Forward moves by `advanceTask` are
[`ADVANCES`](../../../src/sortyard/api/handlers.py#L315); side states `blocked`, `handed_back`,
`cancelled` ([L287](../../../src/sortyard/api/handlers.py#L287)).

```mermaid
stateDiagram-v2
    [*] --> backlog
    backlog --> todo: markTaskReady
    todo --> claimed: claimTask
    claimed --> in_progress
    in_progress --> in_review
    in_review --> in_progress
    in_review --> merging
    merging --> done
    claimed --> handed_back: handBackTask
    todo --> blocked: blockTask
    blocked --> todo: unblockTask
    todo --> cancelled: cancelTask
```

## Intended use

- **The owner and leads** file work as backlog entries (`sortyard-backlog add`), order it, admit
  it to a lane, and answer asks with `requestItemChange`
  ([operations](../operations.md#filing-and-admitting-work)).
- **A filer token** (the owner's own agent) files entries and reads, nothing else
  ([migration 0011](../../../charts/sortyard/migrations/0011_filer_role.sql#L1)).
- **A grooming agent** files and admits within its project.
- **Other subsystems** write here through the same functions: the findings filer files open
  findings of merged items as entries; the red-main observer admits triage items; a `defer`
  answer admits a follow-up item.
- **The console** reads items, backlog and asks, and answers an ask from its Inbox with
  `requestItemChange` ([15](15-console-concierge-views.md)).
- **Not for** Sortyard's own roadmap: that is the Plane board. `backlog_entry.source` can carry a
  Plane reference, but no importer is in this repository
  ([0006 comment](../../../charts/sortyard/migrations/0006_backlog_entries.sql#L3)).

## Doctrine it carries

- [R5. Work is never discarded](../doctrine.md#r5-work-is-never-discarded): an ended item's id is
  refused at admission, so its record is never overwritten; `replaces` moves the links of the
  item it replaces instead; input versions are write-once.
- [R7. Reviewer text stays with its item](../doctrine.md#r7-reviewer-text-stays-with-its-item): a
  `defer` follow-up and a filed entry carry finding references, never reviewer text
  ([`admit_follow_up`](../../../src/sortyard/api/handlers.py#L2967)); an item admitted from a
  filed entry may name only its own project's item as its source.
- [R9. No finding is dropped](../doctrine.md#r9-no-finding-is-dropped): a person's `direct`,
  `continue` or `re-scope` carries the open findings forward with the answer
  ([`answer_checked`](../../../src/sortyard/api/handlers.py#L3135)); only an admin closes a grave
  one; a scope never sets a security or data-loss finding aside.

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| Spec or lane check fails at admission | 422 `admission`, `reasons` list | not shown (console does not admit) | no |
| Same id, other content | 409 `different_item` (item), 409 `different` (entry) | no | no |
| Workflow engine down at admission or answer | 503 `engine`. Admission rolls back the item, links, spec and audit, but a new item's `item_pin`, committed on its own connection before the start ([`keep_pin`](../../../src/sortyard/api/handlers.py#L3746)), stays, so a retry pins the same. An answer that brought an input version has already committed it ([after-commit signal](../../../src/sortyard/api/handlers.py#L3091)); a retry writes no new version. An ordinary answer is rolled back | no | no |
| Item's workflow gone when answering | 409 `no_workflow` | no | no |
| Answer does not fit the question | 422 `answer` with `cause` and `answers` | no | no |
| Role not granted the answer | 403 `decision_policy` with `roles` that may | no | no |
| Non-admin closes a security or data-loss finding | 403 `decision_policy` | no | no |
| Amend an item in work | 409 `in_work` | no | no |
| Amending turned off by the chart (`items.amendInPlace`) | 503 `setting` | no | no |
| Links would make a cycle | 422 `cycle` with the cycle | no | no |
| Blocker withdrawn, item would wait for ever | an ask with `cause: blocker-withdrawn` and `blockers` | the Inbox, and the project view's "Open asks" table | no |
| Ask left unanswered 24 hours | item goes to `decision`, policy withdraws it; timeline shows it | the item leaves the Inbox; its ask's page says that it ended by its default | no |
| Lane file malformed or duplicated | API and kernel do not start | console unavailable | no |
| Lane removed from files while items name it | admission 422 `unknown-lane` for new items. **Not verified:** what running items do | no | no |
| Nobody looks at the asks | nothing: there is no delivery | the Inbox count, only if someone opens the console | no |

## Built vs designed

**Built (code at `10397b99`):** the backlog with rank and CLI (SORTYARD-273, 274, 275, Done);
admission with feasibility (SORTYARD-277, Done); open asks with held counts, reroute and the
blocker-withdrawn case; person answers checked against the pinned table and policy; amend in
place; scope; the older Task, Decision and Lane document APIs.

**Gaps and designs:**

- **SORTYARD-340** `sy-asks-inbox` (Backlog). Designed in meta-harness
  `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`, not built. It adds
  typed asks (choice, approval, document, prototype and guided change reviews), each with a
  schema in the registry and a console renderer; each ask pins the content hash of its material;
  an answer is a private draft until sent, and sending makes one `requestItemChange`; the thread
  shows when the workflow accepted the signal and when the next Job started with it; asks that
  do not block (an agent posts and keeps working, the answer arriving as input to the next Job).
  The console's Inbox has the private draft and the delivery steps already.
  Today an ask has one shape (a cause and a list of answer verbs), carries no material, and an
  agent can ask only by stopping. No operation for any of this is in `spec/openapi.json`.
- **Delivery of asks** to people: SORTYARD-320 to 329 (Backlog), [07](07-notifications-and-connectors.md).
- **Consistency check** of cases against out-of-scope: SORTYARD-278 (Todo). **Risky platform
  items to local agents:** SORTYARD-280 (In Review). **Spec stage:** SORTYARD-283 (Backlog).
- **An amended spec** passes only the shape check
  ([`spec_reasons`](../../../src/sortyard/kernel/admission.py#L133), called at
  [handlers.py](../../../src/sortyard/api/handlers.py#L3303)), not feasibility or the bounded-spec
  check.
- **Retirement** of the Task, Decision and Lane document operations named by SY-DEC-039 has not
  happened: they are still in `OPERATIONS`.

## Standing alone

Given a workflow engine and an identity layer, this subsystem is a small work tracker with a
strong admission gate. It could expose: ranked backlogs per project with idempotent creates; an
admission check that returns every reason; items ordered only by blocker links; an ask list
ranked by how much work each holds up; and answers checked against a per-item table and role
policy before they are sent. It would need from outside: something that runs an item and takes
a signal (start once, signal, not-found); a state table that lists answers by cause and a
policy that says which role may give each; an authenticated caller with a project scope and an
audit sink that refuses a write with no accountable party; and lane definitions (repositories,
projects, bases) to check items against. It does not need the console, the runner or the
credential subsystems.
