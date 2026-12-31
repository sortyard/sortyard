# Workflow management

**Checked against:** sortyard `10397b99` (main, 2026-12-11). **Components:** [5. Workflow system](../components/05-workflow-system.md)
**State:** partial. One workflow ("change", state table version 9) is built and runs every item; the design, non-code and spec-stage workflows are designed only.

Workflow management is the part of Sortyard that decides how an item moves. It has three pieces:
a **state table** (data: states, owners, limits, defaults, outcomes), a **decision policy**
(data: who may answer which stop, and what the system answers by rule), and one generic
**interpreter**, `item_workflow`, that runs any table on the durable engine. Terms are defined
in [Concepts: the workflow](../concepts.md#the-workflow); the states one by one are on
[An item's life](../item-life.md#the-states).

## Boundary

**Inside:**

- loading and checking a state table: [`kernel/states.py`](../../../src/sortyard/kernel/states.py) and the shipped
  [`kernel/item_states.toml`](../../../src/sortyard/kernel/item_states.toml) (version 9);
- loading a decision policy and matching a question to a rule: [`kernel/policy.py`](../../../src/sortyard/kernel/policy.py) and the shipped
  [`kernel/decision_policy.toml`](../../../src/sortyard/kernel/decision_policy.toml);
- the interpreter: [`kernel/item.py`](../../../src/sortyard/kernel/item.py) (`item_workflow`, the three steps it calls, the
  rules levels 1–9);
- the decision step as the kernel wires it: [`decide`](../../../src/sortyard/lane/runtime.py#L650) in `lane/runtime.py`;
- the checks a person's answer passes before it reaches the workflow:
  [`request_item_change`](../../../src/sortyard/api/handlers.py#L3046), [`answer_checked`](../../../src/sortyard/api/handlers.py#L3135).

**Outside:**

- storing, versioning, adopting and pinning tables and policies: [Definitions registry](12-definitions-registry.md);
- the engine (timers, signals, replay): [Job orchestrator](04-job-orchestrator.md);
- the owners' work (Jobs for build, fix, review; the CI and merge adapters; the planner):
  [Harness runner](03-harness-runner.md), [Environment and workspace](13-environment-and-workspace.md);
- the item rows, runs, links, queue and asks the transitions project into: [Task tracker](08-task-tracker.md);
- roles, two-party audit and the append-only ledger: [Identity, policy and audit](09-identity-policy-audit.md);
- the evidence a Job's result is read from (sealed sentinel, witness, whole result):
  [Evidence and doctrine](10-evidence-and-doctrine.md);
- capacity waits and the scheduler's slots: [Budget and capacity](11-budget-and-capacity.md);
- what starts an item (today only admission through the API): [Triggers and event intake](06-triggers-and-event-intake.md).

## Abstractions it provides

| Contract | What it promises | API and code |
|---|---|---|
| **Zero-stall table** | A table loads only if every state a waiting item can sit in has an owner, a limit, a default at the limit and a typed reason; no state is called `blocked`; exactly one initial state; a terminal state exists; every state reaches a terminal state and is reachable; a decision never leads to a decision; a decision's `on-repeat` leads to a wait on a named need. | [`states.load`](../../../src/sortyard/kernel/states.py#L462), [`states.errors`](../../../src/sortyard/kernel/states.py#L568) (every broken rule, not only the first) |
| **Pinned replay** | An item runs to its end on the table record it started with. The record is rebuilt on every replay with `from_record`, which checks nothing, so rules the loader gains later never refuse a running item. | [`to_record`](../../../src/sortyard/kernel/states.py#L603), [`from_record`](../../../src/sortyard/kernel/states.py#L669), [`start_item`](../../../src/sortyard/kernel/item.py#L170) |
| **Rules by level** | Up to rules level 8 the interpreter applies the rules the code held for that table version; from level 9 every such rule is a key of the table (`review`, `probe`, `history`, `progress`, `slot`, `not-by-table`, `always-person`, `running`, `answers`). | [`Rules`](../../../src/sortyard/kernel/item.py#L414), [`rules_of`](../../../src/sortyard/kernel/item.py#L441), [`RULES_IN_TABLE`](../../../src/sortyard/kernel/states.py#L48), [`_rules`](../../../src/sortyard/kernel/states.py#L338) |
| **Every stay ends** | Each stay takes the owner's outcome or its limit, whichever comes first; at the limit the declared default applies. An outcome the state does not know is not acted on: the item waits out the limit. | [`item_workflow`](../../../src/sortyard/kernel/item.py#L644), [`_Inputs.next`](../../../src/sortyard/kernel/item.py#L595), [`_apply_default`](../../../src/sortyard/kernel/item.py#L275), [`_limit_for`](../../../src/sortyard/kernel/item.py#L284) |
| **One-pass decision** | A decision state answers in the pass that asks: the policy's answer, else the item's own default, else the table's, recorded with the question, the answer, how to reverse it and its source. | [decision block](../../../src/sortyard/kernel/item.py#L773), [`_is_answer`](../../../src/sortyard/kernel/item.py#L160), [`Policy.decide`](../../../src/sortyard/kernel/policy.py#L59) |
| **Stop on evidence, never on a count** | The table's own answer is given to a question once; a repeat, a cause in `not-by-table` or `always-person`, or a wait on "a different answer" gets the `on-repeat` answer (escalate). A recheck that fails on the same head, or (with `progress`) the same work on the same head, is `no-progress`, which a person answers. | [escalation rule](../../../src/sortyard/kernel/item.py#L796), [recheck no-progress](../../../src/sortyard/kernel/item.py#L1134), [progress check](../../../src/sortyard/kernel/item.py#L1149) |
| **Change by request only** | Nothing outside the workflow changes an item's state. A person sends a request; the workflow takes the item to its decision with the request as the question. A request is applied once, and a request bound to a stay is taken only in that stay. | [`send_request`](../../../src/sortyard/kernel/item.py#L240), [`_Inputs._new_request`](../../../src/sortyard/kernel/item.py#L575); served as [`requestItemChange`](../../../spec/openapi.json#L19248) (admin, operator) |
| **Checked person answers (D3)** | An answer must be one the question's cause lists (422), the pinned policy must grant it to the caller's role (403 naming the role that would be granted), and under the shipped default policy closing a security or data-loss finding takes an admin (403); an adopted policy may grant it to an operator. | [`answer_checked`](../../../src/sortyard/api/handlers.py#L3135), [`policy.grants`](../../../src/sortyard/kernel/policy.py#L78), [`policy.cause_of`](../../../src/sortyard/kernel/policy.py#L90) |
| **Readable question** | `getItem` lists an open question's cause and the answers it takes, from the item's pinned table. | [`question_answers`](../../../src/sortyard/api/handlers.py#L2861), [`getItem`](../../../spec/openapi.json#L16956); escalations in [`listProjectAsks`](../../../spec/openapi.json#L16024) |
| **Transition record** | Every transition is recorded by the record step before the item moves on; the record carries the table version and, from level 9, whether the stay gives the slot back. | [record step call](../../../src/sortyard/kernel/item.py#L740); read back as [`getItemTimeline`](../../../spec/openapi.json#L17394) |

The owner names a worker must register are the table's: [`register`](../../../src/sortyard/kernel/item.py#L117)
refuses a worker that lacks one, so a state with no worker is found at start, not by an item
waiting in it. The decision step gets one attempt ([`max_attempts=1`](../../../src/sortyard/kernel/item.py#L156)); owners
and the recorder are retried until they succeed.

## Abstractions it depends on

| Contract | Provided today by |
|---|---|
| A durable workflow engine with replay, signals, durable timers and steps with timeouts and attempts | [Job orchestrator](04-job-orchestrator.md): `sortyard.engine` (`Context`, `Registry`, `Engine`) on Temporal |
| A resolved, checked, pinned table and policy per item | [Definitions registry](12-definitions-registry.md): [`pin_for`](../../../src/sortyard/api/handlers.py#L3666) at admission; the policy read back by [`pinned_policy`](../../../src/sortyard/lane/runtime.py#L628) from `item_spec.decision_policy` |
| Owners that do a state's work and report an outcome (inline or by signal) | [Harness runner](03-harness-runner.md) (executor, reviewer Jobs), CI and merge adapters, the dependency planner ([Environment and workspace](13-environment-and-workspace.md)) |
| A recorder that writes the item row, runs and one ledger event in one transaction, and gives the slot back | [Task tracker](08-task-tracker.md): [`Ledger.record`](../../../src/sortyard/kernel/ledger.py#L241), the record step in [`lane/runtime.py`](../../../src/sortyard/lane/runtime.py#L515) |
| Roles on the caller and an audit entry per request | [Identity, policy and audit](09-identity-policy-audit.md): `req.principal.role`, `store.audit` |
| Results that cannot be forged by the agent, and whole review results | [Evidence and doctrine](10-evidence-and-doctrine.md) |

## Mechanics

### Data model

The workflow keeps its own state in the engine's history, not in tables. What it writes goes
through the record step:

| Table | Migration | What workflow management puts there |
|---|---|---|
| `sortyard.item` | [`0003_kernel_items.sql:16`](../../../charts/sortyard/migrations/0003_kernel_items.sql#L16) | state, owner, limit, reason per transition; a direct update of state columns is refused by [`item_state_guard`](../../../charts/sortyard/migrations/0003_kernel_items.sql#L77) |
| `sortyard.item_run` | [`0003_kernel_items.sql:43`](../../../charts/sortyard/migrations/0003_kernel_items.sql#L43) | one run per stay; append-only |
| `sortyard.event` | [`0001_domain_and_ledger.sql:658`](../../../charts/sortyard/migrations/0001_domain_and_ledger.sql#L658) | one event per transition ([`event_for`](../../../src/sortyard/kernel/ledger.py#L110)) with `facts.decision` = question, answer, reverse, source; written with the item row by [`record_item_transition`](../../../charts/sortyard/migrations/0003_kernel_items.sql#L145) |
| `sortyard.item_spec` columns `definitions`, `merged_states`, `decision_policy` | [`0021_item_definitions.sql:19`](../../../charts/sortyard/migrations/0021_item_definitions.sql#L19) | the pinned policy the decision step answers from |
| `sortyard.item_pin` | [`0021_item_definitions.sql:28`](../../../charts/sortyard/migrations/0021_item_definitions.sql#L28) | the table record the workflow was started on (write-once) |
| `sortyard.item_input` | [`0022_item_inputs.sql:12`](../../../charts/sortyard/migrations/0022_item_inputs.sql#L12) | a new input version written by a `change-spec`, `re-scope` or `relink` answer before the signal ([`answer_inputs`](../../../src/sortyard/api/handlers.py#L3248)) |

### The shipped state machine (version 9)

From [`item_states.toml`](../../../src/sortyard/kernel/item_states.toml#L304) lines 304–468. Waits on a need and
the decision surround the main path; every state not shown as terminal has a limit and a default.

```mermaid
stateDiagram-v2
    [*] --> planning
    planning --> admitted: ready or prerequisite
    planning --> waiting: gap
    planning --> decision: unknown-need
    admitted --> building: dispatched
    building --> checking: built
    checking --> reviewing: green
    checking --> fixing_checks: red
    checking --> waiting_on_ci: dependency-unavailable
    checking --> waiting_on_base: red-on-base
    fixing_checks --> checking: fixed
    reviewing --> merging: approved
    reviewing --> fixing: findings
    reviewing --> checking: moved
    fixing --> checking_after_fix: fixed or replied
    checking_after_fix --> merging: green
    checking_after_fix --> fixing: red
    merging --> merged: merged
    merging --> reviewing: unreviewed
    merging --> fixing: conflict
    waiting --> planning: closed
    decision --> escalated: escalate
    decision --> withdrawn: withdraw
    escalated --> decision: answered or limit
    merged --> [*]
    withdrawn --> [*]
```

(`fixing_checks`, `checking_after_fix`, `waiting_on_ci`, `waiting_on_base` stand for the
hyphenated state names.) Limits by state: planning 10m; building and both fixing states by risk
tier 30m/1h/2h; checking 10m with a `running` ceiling of 3h; reviewing 30m; merging 30m; waits
and escalated by need, otherwise 24h; decision `same-pass`. Slot release (`slot = "release"`) is
set on planning, waiting and escalated ([lines 307, 382, 455](../../../src/sortyard/kernel/item_states.toml#L307)). The
`progress` key is defined in the format but set on no state of the shipped version 9 table, so
the general repeat-head guard is off; the recheck guard is not keyed on it and is on.

The decision state ([line 422](../../../src/sortyard/kernel/item_states.toml#L422)) lists:

- `not-by-table` outcomes `unknown-need`, `stuck`, `no-change`, `unresolved`, `unproven`,
  `output-unavailable`, `unrelated-failure`, `unanswered-after-fix`, `result-unreadable`, and
  causes `no-progress`, `output-unavailable`;
- `always-person` causes `no-progress`, `output-unavailable`;
- no `auto-direct`: that key (sy-fix-diff-hold-auto-direct) is a rules level 10 key, set in no
  shipped table (nor the spec-stage or design-stage tables made from it). A project's own level
  10 table turns it on, adopted only once the deployment names level 10 in
  `SORTYARD_ADOPT_LEVEL` (every kernel and worker that may run its items replays it). There the
  first question on an item with a listed outcome (`unanswered-after-fix`) is answered `direct`
  by the table itself, and the fix the held review's `findings` lead to (a state in fix mode,
  never the build) is handed its findings whole, as a person's `direct` with `carry_held`. Only
  on a report the lane proves whole (read back by its digest, or `dropped: 0` said by a worker
  that counts on a message it did not cut: `whole` on the outcome; the worker decides this on
  the message as finally packed, and one it cut says `clipped` and names its digest; a findings
  report is never sent as a failure: the digest goes on first, trailing findings leave the message
  until it fits, and one whose digest alone cannot fit is sent `result-unreadable`, naming the kept
  log and the digest: the lane reads the report back whole by the digest first and answers from
  it, and only one it cannot read back is put to a person), and only as the final answer: a cause under
  `always-person` or `not-by-table`, a merge-gate hold, or a second such question on the item
  goes to a person, as do findings left out, the overflow slot, or earlier findings of unknown
  answer (R9). The checker refuses a review's `findings` that lead to no fix-mode state;
- the way out of `reviewing`'s `fix-rounds = 2` (sy-two-rounds-then-out), which needs no level of
  its own: an item has at most two fix rounds after its first review. The first held review of a
  fix's diff goes to the second round by the table's own direct, under the conditions above; when
  the review after the second still holds, or any answer would lead to a third, the item is
  withdrawn, no person asked. Its stay says only `rule: fix-rounds-spent`, its pull request is
  closed with one fixed line, and `listProjectAsks` lists it until `requestItemChange`
  `start-over` files its spec as a new item, without the `finding` data of an item filed from
  review findings. A result nobody could read, or a report not proven whole, stays a person's
  (R9). An adopted table without the key gets it as a new item is admitted
  (`states.with_fix_rounds`), unless the `withdraw` of a review's own decision is missing, or
  leads to no terminal or to one that names a lifecycle (`merged`): that is no way out, and a
  person answers there as before. Another decision without one (a wait's, say) does not matter.
  A review's own decision is the one its `unanswered-after-fix` names; without that route, the
  first that can withdraw of those its other routes and default lead to, or, when they lead to
  none, of the table's.
  An item under way keeps the table it is pinned to;
- the table's own default answer `resume`, with `on-repeat = "escalate"`;
- answers by cause ([lines 438–451](../../../src/sortyard/kernel/item_states.toml#L438)), including the special targets
  `@origin` (the stay the decision came from), `@asked` (the state of the escalated question)
  and `@fix` (the fix after a review, else the build: [`fix_state`](../../../src/sortyard/kernel/item.py#L540)).

### The shipped decision policy

[`decision_policy.toml`](../../../src/sortyard/kernel/decision_policy.toml) has three rules that answer without a person:
an operator's `withdraw` and `recheck` requests are honoured, and an escalation unanswered at its
limit is withdrawn. The rest are D3 grants (`via = "answers"`): an operator may give every listed
answer except `waive`, `defer` and `accept-out-of-scope` on a grave finding (those rules carry
`kind = "other"`); an admin may give every answer. Rules match on the keys in
[`MATCH_KEYS`](../../../src/sortyard/kernel/policy.py#L29); the first match answers.

### The decision step

[`decide`](../../../src/sortyard/lane/runtime.py#L650) runs in the kernel. A question whose detail carries the rule
`fix-diff-review` is answered `escalate` before any policy is read (a held review of a fix's
diff goes to a person, except the first one on an item whose table lists its outcome in
`auto-direct`, which the interpreter answers `direct` without asking this step). Otherwise it reads the item's pinned policy (or the deployment's,
for an item admitted before pins), asks `Policy.decide`, and adds what a person's answer carries
([`policy.detail`](../../../src/sortyard/kernel/policy.py#L118): the head to go on from, findings closed or carried, a
person's direction, an input version).

The interpreter then applies the escalation rule ([item.py:796–807](../../../src/sortyard/kernel/item.py#L796)):

- `again` if this (state, cause, outcome, action) has had the table's answer before, or the
  cause or outcome is in `not-by-table`;
- `escalate` if the source is the table and `again`, or the item waits on "a different answer",
  or the cause is `always-person` (this overrides a policy answer);
- a request is never a repetition: a person's request is paced by the person.

### Main path: a person answers an escalated item

```mermaid
sequenceDiagram
    participant P as Person
    participant API as API requestItemChange
    participant DB as Postgres
    participant E as Engine
    participant W as item_workflow
    participant D as decide step
    participant R as record step
    P->>API: POST items/ID/requests answer and reason
    API->>DB: read stay, pinned table and policy
    API->>API: answer fits cause, pinned policy grants role
    alt the answer brings an input version
        API->>DB: write input version, audit create item_request
        API->>DB: commit
        API->>E: signal sortyard.item.input kind request, after commit
    else an ordinary answer
        API->>E: signal sortyard.item.input kind request, inside the request transaction
        API->>DB: audit create item_request, then commit
    end
    API-->>P: 202 with request id
    E->>W: request delivered to the escalated stay
    W->>D: question with cause request
    D->>DB: read item_spec.decision_policy
    D-->>W: answer, reverse, detail
    W->>R: transition with decision facts
    R->>DB: item row, run, event in one transaction
    W->>W: target state, or queue first if the slot was given back
```

An answer that brings an input version is committed before the workflow hears of it, so the work
it starts reads that version; any other answer is signalled before the request commits
([`request_item_change` signal paths](../../../src/sortyard/api/handlers.py#L3091),
[after-commit hook](../../../src/sortyard/api/routing.py#L237)).

When the item had given its slot back (escalated, waiting, planning) and the answer sends it to
work, the workflow goes to the queue first and holds the work in `then` until the scheduler
grants a slot ([item.py:877](../../../src/sortyard/kernel/item.py#L877)).

### Requests during work

A request that arrives while the item is in a work state interrupts the stay
([item.py:1042](../../../src/sortyard/kernel/item.py#L1042)). If the answer resolves to `@origin`, the interrupted
stay resumes with the same dispatch and deadline, and outcomes that arrived meanwhile are kept.
The request never reaches a running agent; it is a signal to the workflow between Jobs.

## Intended use

- **Lead and operators** answer stops with `requestItemChange` (CLI or API) after reading the
  question in `getItem` or the project's asks. The console sends one from an ask's
  page ([15](15-console-concierge-views.md)).
- **Workspace and project admins** change how items move by adopting a new table or policy
  through the registry; the next admitted item runs under it, running items keep theirs.
- **The kernel** runs one `item_workflow` per item on the engine.
- **Other subsystems** use the stops as their signals: the task tracker lists escalations as
  asks, budget and capacity drive the capacity waits, and the evidence subsystem's outcomes
  (`result-unreadable`, `unanswered-after-fix`) become stops.

## Doctrine it carries

- [R9. No finding is dropped](../doctrine.md#r9-no-finding-is-dropped): `result-unreadable` and
  `unanswered-after-fix` are `not-by-table`, so they reach a person, but where `fix-rounds` sends
  the hold to its next round or, its rounds spent, withdraws the item: the finding stays open on
  the ended item and nothing merges. Any other held fix-diff review is
  escalated by the decision step whatever the policy says, and so is `result-unreadable`, which
  no policy answers (`PERSON_ONLY` in `kernel/policy.py`: its findings are not in hand, so the
  fixer is never sent without them). On a table before `result-unreadable` the lane gives the
  same stop as `unanswered-after-fix` (or `unrunnable`), marked `person_only`
  (`PERSON_ONLY_MARK`), which no policy, item default or table answers either, `auto-direct`
  included: the decision checks the mark first, before any table entry. A person-only
  outcome ends its stay before any outcome filter or pinned route: it goes to the decision, or,
  on a pinned table with no decision state, to the state a person owns (cause `person-stop`:
  an ask, whose stay gives the lane slot back). A fix-diff hold on a table without
  `unanswered-after-fix` is `unrunnable`, marked `person_only` too. A held review the table's
  `auto-direct` does not answer goes by the decision's person route (an answer leading to a
  state the person owns), never an on-repeat answer that leads elsewhere; a decision with no
  person route sends it to its on-repeat answer. Wherever a person-only stop lands (the person
  route, that on-repeat wait, or the ask on a table with no decision), its stay is opened in one
  place with no limit and no default: no owner is dispatched, the state's timer and default and
  any on-repeat fallback never move it, and only a person's request (or their answer to the ask
  they own) leaves it (`_hold_for_person`). All of this is behind
  the workflow patch `PERSON_STOP_PATCH`, so a history recorded before it replays as it ran.
  The stop is checked at expiry too: a person-only stop entered before that patch (its timer
  armed) takes no default when the timer fires after this code is deployed; the item stays held,
  with no new timer, until a person answers. That branch is behind `EXPIRY_HOLD_PATCH`, so a
  history whose timer already took the default replays as it ran. No record shape is
  classified beyond that: one rule at fixer dispatch covers every other route. A fix stay
  (`fixing`, `fixing-checks`) never opens with no finding to fix (no `findings` entry, no
  `finding` text) and no person's direction (a person's request answering the decision that led
  there). Whatever led there (a timer's default, a decision's, an on-repeat wait's, any table or
  level, a legacy `unrunnable` recording only a head and reason), the item goes instead to the
  person's stop (the decision's person route, else the table's first person-owned state), cause
  `person-stop`, held there with no timer and no default (`_unfounded_fix`). That branch is
  behind `FIX_DISPATCH_HOLD_PATCH`, so a history that dispatched such a fix replays as it ran.
  checkDefinition refuses a review that takes none of the fallback outcomes and defaults to a
  fix, one without `unanswered-after-fix` that leads `unrunnable` (or its default) to the
  executor, and a table with a review, no decision and no person's state. Closing a grave finding takes an
  admin under the shipped default policy (an adopted one may grant it to an operator); a person's answer carries open findings forward
  (`carry`, [item.py:813](../../../src/sortyard/kernel/item.py#L813)).
- [R4. Collect before delete](../doctrine.md#r4-collect-before-delete): the workflow's record step
  for a terminal state does not let the item end until every Job of it is collected
  ([runtime.py:531](../../../src/sortyard/lane/runtime.py#L531)); the rule itself is the harness runner's.
- [R8. Findings are data](../doctrine.md#r8-findings-are-data): what the decision hands a fix
  (findings, direction) goes into the fix's detail, not into the spec; the brief is built by the
  harness runner.

## Failure modes and how they show

| Failure | API | Console | Board |
|---|---|---|---|
| Answer not listed for the question's cause | 422, code `answer`, body names `cause` and `answers` ([handlers.py:3156](../../../src/sortyard/api/handlers.py#L3156)) | none | none |
| Pinned policy does not grant the role the answer | 403, code `decision_policy`, `roles` that would be granted ([handlers.py:3230](../../../src/sortyard/api/handlers.py#L3230)) | none | none |
| Role the pinned policy does not grant closing a security or data-loss finding (an operator, under the shipped default) | 403, code `decision_policy`, `roles` that would be granted (`["admin"]` under the default), detail `the answer A would close a K finding: it takes the role admin (the role R may not close one)`; on a table with or without `answers` ([`policy_granted`](../../../src/sortyard/api/handlers.py)) | none | none |
| Item has no running workflow | 409, code `no_workflow` ([handlers.py:3085](../../../src/sortyard/api/handlers.py#L3085)) | none | none |
| Engine not reachable | 503, code `engine` ([handlers.py:3088](../../../src/sortyard/api/handlers.py#L3088)) | none | none |
| Item on a table with no `answers` | No pre-check but a closing answer's on a security or data-loss finding, which the pinned policy's rules for a person's answers decide as above (the shipped default's if the pinned policy has none) and which, granted, is sent checked so a granted waiver of a held fix-diff review approves its head; any other answer, kind other included, is sent unchecked as before: 202; the decision step answers from the policy's first three rules or falls to the defaults; the answer and its `source` are on the timeline | none | none |
| Owner replies with an outcome the state does not know | Waits out the limit, then the default; the event's `cause` is `unknown-outcome` and `outcome` names it ([item.py:967](../../../src/sortyard/kernel/item.py#L967)) | Timeline, if a view shows it | none |
| Owner step fails | Default applies with cause `owner-failed` | Timeline | none |
| Decide step fails | One attempt; treated as no reply, so the item's or the table's default answers | Timeline (`source`) | none |
| Same question, same answer, or a not-by-table cause | Item goes to `escalated`, gives back its slot; an `escalation` event names who is asked ([`Ledger.escalate`](../../../src/sortyard/kernel/ledger.py#L255)) | Asks, where a view reads `listProjectAsks` | none |
| Nobody answers an escalation | Withdrawn at the limit (24h default) by the policy's third rule; terminal `withdrawn` | Timeline | none |
| A stored definition fails today's checks at admission | 422, code `admission`, `reasons` ([handlers.py:3696](../../../src/sortyard/api/handlers.py#L3696)) | none | none |
| Worker lacks an owner the table names | Kernel refuses to start the worker ([item.py:117](../../../src/sortyard/kernel/item.py#L117)) | none | none |

## Built vs designed

**Built:** the table format with rules level 9 keys, the loader and its zero-stall checks, the
interpreter with replay of levels 1–9, the decision policy and its matcher, D3 person answers
with role grants by the pinned policy alone (closing a grave finding takes admin by the shipped
default, I156), pinning per item, the recheck no-progress guard
(SORTYARD-281 **Done**), one full review per item and diff reviews after it (SY-DEC-024, SY-DEC-043).
State table and ledger from SORTYARD-159 **Done** and SORTYARD-160 **Done**.

**Built: the command workflow** (sy-command-runs). A project that follows `command-stage` admits a
spec with `workflow: command` and a `command` object: `argv` (a list, no shell), `ref` (a branch
or full commit id, the item's base by default), `limit` (minutes, 1 to 1440, required), `secrets`
(names the lane's file declares) and `results` (one folder, `out` by default). Admission records
the commit `ref` names as `command.commit`, read by the kernel service through the engine
([`command_ref`](../../../src/sortyard/kernel/command_ref.py)), as the API holds no GitHub
credential: a ref that names nothing is refused (422 `unknown-ref`), and one that cannot be read
admits nothing (503). The branch may move after that. The grant leads to
`running`, whose one Job runs the command; exit 0 is `delivered`, and any other exit, or the
limit, is a decision for a person with `restart`, `withdraw` and `wait`. A restarted command finds
the results of the try before it in its folder, unless the answer brings `fresh: true`. There is no
review, pull request, CI or retry by itself. Any other item passes `running` at once, with no Job.
How the Job runs is in [03](03-harness-runner.md#a-commands-job).

**Designed only:**

- the design workflow (design, design review against doctrine, change; risky items routed by
  rule): SORTYARD-284 **Backlog**, [`decisions/design-workflow.md`](../../decisions/design-workflow.md); the interim refusal of
  risky items with `needs-local-agent` is SORTYARD-280 **In Review**;
- the non-code workflow: SORTYARD-299 **Backlog**, [`decisions/workflow-noncode.md`](../../decisions/workflow-noncode.md);
- the spec stage before build: SORTYARD-283 **Backlog**, [`decisions/spec-stage.md`](../../decisions/spec-stage.md);
- routine stops answered by the concierge by rule: SORTYARD-302 **Backlog**;
- steering a running job: SORTYARD-301 **Backlog** (today a request reaches the item only between Jobs);
- workflows as a DAG of phases with gates inside a job definition: SORTYARD-334 **Backlog** and
  meta-harness `projects/sortyard/ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`.

**Gaps against the vision:** one workflow, "change", for every item. A stop already names most
of what meta-harness `projects/sortyard/FIX-CHECKLIST.md` class 2 asks: [`getItem`](../../../spec/openapi.json#L16956)'s ([schema](../../../spec/openapi.json#L17167))
`stop` ([`stop_of`](../../../src/sortyard/api/handlers.py#L2739), [returned fields](../../../src/sortyard/api/handlers.py#L2812))
carries `phase` (the state it stopped from), `workflow.name`, `workflow.table` (the pinned
state-table ref), `workflow.table_version`, `log`, and `fired` (cause, outcome, limit action,
request answer, decision answer, who decided, need, and a held fix-diff review's counts), names
only. What stays designed is the rule: `stop` does not name the table transition or
decision-policy rule that produced it. The state names `checking`, `reviewing` and `fixing` are guarded: a table may not
drop or re-own them ([`GUARDED`](../../../src/sortyard/definitions.py#L67)), so a second workflow without them cannot
be adopted yet.

## Standing alone

Workflow management is a generic, data-driven state machine runner. On its own it could offer:

- **a table format and checker** (pure functions of text: `states.load`, `states.errors`,
  `policy.load`, `policy.errors`), usable by any tool that wants to validate a workflow;
- **an interpreter** that runs any table with three injected steps (owners, decide, record) on
  any engine that gives replay, signals and durable timers;
- **a decision contract**: question in, `{answer, reverse}` out, with escalation on repetition
  and person answers checked by cause and role.

It would need from outside: a durable engine (today Temporal through `sortyard.engine`), a store
for pinned definitions, a recorder that persists each transition atomically, owners for each
owner name, and a caller identity with roles. Its coupling to Sortyard's delivery domain is in
the shipped table's state names, the guarded states in the registry, and outcome names the
interpreter knows (`unreviewed`, `output-unavailable`, `red-on-base`, `unrelated-failure`,
`result-unreadable`, `unanswered-after-fix`: [item.py:334–348](../../../src/sortyard/kernel/item.py#L334)).
