# Design: the non-code workflow (SORTYARD-299, `sy-workflow-noncode`)

- **Status:** superseded on 2026-12-18 by [`workflow-noncode-settled.md`](workflow-noncode-settled.md), the lead's settled design for `sy-workflow-noncode-v4`: no registry generalisation; the change table customised per project (as SY-DEC-045/046). Kept for its problem statement and history.
- **Component:** PLATFORM-VISION #5, Workflow system. Today: "one workflow ('change') only."
- **Source:** FIX-CHECKLIST Class 5 — "A workflow exists for non-code tasks (research, ops,
  writing)." A non-code task has no build, no CI, no merge; its "done" is a named artifact a
  reviewer accepts, not a green test.
- **Problem evidence:** the only workflow the engine runs today is the change table
  (`item_states.toml`), whose terminal is a *merged change* and whose spine is
  `building → checking → reviewing → fixing → merging`. A research, ops or writing task admitted
  today either has no home or is forced through states (`checking`, `merging`) that have no
  meaning for it — it would wait in `checking` for CI that will never run. The non-code task is
  the second case (after 284's design workflow) that proves the engine must accept a workflow
  whose shape is not the change table's.

## The one rule

**A non-code task (research, ops, writing) runs its own workflow — drafting → review →
delivered — whose "done" is a named acceptance artifact that a reviewer accepts, never a green
test or a merge; and that workflow is a *second workflow kind* the definitions registry accepts
under the same generalization SORTYARD-284 names, not a new relaxation this item re-invents.**
There is one non-code workflow kind, customized per project (I112), not a non-code branch bolted
onto the change table.

## It is a workflow, not a change-table variant — and it depends on 284's registry generalization

A workflow is a state table run by the one generic engine: `item.py` runs `item_states.toml`,
`definitions.py` registers the single state-table kind (`NAME = "item"`,
`src/sortyard/definitions.py:96`), and the loader REFUSES any table that drops or re-owns the
guarded states `checking`/`reviewing`/`fixing` (`GUARDED = ("checking", "reviewing", "fixing")`,
`src/sortyard/definitions.py:67`; the per-state check at `definitions.py:279–293`) or that does
not end in exactly one terminal state named `merged` with `lifecycle = "merged"`
(`definitions.py:328–345`). A non-code table has **no** `checking`, **no** `fixing`, and its
terminal is `delivered`, not `merged` — so **it would be refused as the registry stands today**,
for exactly the same reason 284's `design_states.toml` would be.

This is the load-bearing fact, and it is also the point where this design must **not** duplicate
284. SORTYARD-284 already names the required change as its first build step:

> "Generalize the definitions registry to accept a second workflow kind — relax the 'every state
> table is the change table' invariant (the hard-coded `checking`/`reviewing`/`fixing`/`merged`
> requirement in `definitions.py`/`states.py`) so a table family can declare its own states and
> terminals." (`docs/decisions/design-workflow.md`, "What this pass builds", step 1.)

**So 299 does NOT re-own the registry generalization. It is a *consumer* of it.** 284 owns one
rule — relax the invariant so a table family declares its own states and terminals — in one place
(`definitions.py`/`states.py`). The non-code workflow is a second workflow family that lands
*after* that generalization exists, declaring its own states and its own terminal `delivered`
through the mechanism 284 builds. If 284's generalization has not landed when 299 is built, 299's
first build step is blocked on it, not a second copy of it. This is the same discipline 284 and
283 hold toward each other ("one rule each; neither subsumes the other").

The non-code table is pinned per item at admission exactly as the change table is (`item_pin`,
migration 0021, `charts/sortyard/migrations/0021_item_definitions.sql:28`; a pinned table replays
on its admitted version, so a new family reaches new items only).

## The state table

Its states, each the standard shape the loader requires of a non-terminal state (owner, limit,
default, reason, `next`; `states.py:291–300`), with `slot = "release"` where the state holds no
lane slot (`slot = "release"` is the one slot rule, `states.py:357–360`):

| State | Owner | Does | Outcomes |
|---|---|---|---|
| `drafting` *(initial)* | `author` | produces the deliverable: the research memo, the ops change-record, the written artifact — and names its **acceptance artifact** (what the reviewer will accept: a finished memo, a runbook that was followed, a doc that meets its brief). Does not touch credentials (boundary below). | `drafted` → `delivery-review`; `needs-direction` → decision; `capacity`/`missing-dependency` → `waiting` (reused as-is) |
| `delivery-review` | `delivery-reviewer` | reads the deliverable against the item's **named acceptance artifact and the spec's acceptance** (did the research answer the question with its sources; is the runbook correct and followed; does the writing meet its brief). This is the analog of `reviewing`, but it judges an artifact, **not** a diff, and there is no CI gate behind it. | `accepted` → `delivered`; `revise` → `drafting` (one bounded round, like the change workflow's single fix round); `needs-direction` → decision |
| `delivered` *(terminal)* | — | the acceptance artifact was accepted. Terminal, `lifecycle = "delivered"` (NOT `merged` — nothing is merged). | — |
| `waiting` | `need` | a wait on a named need (model capacity, a missing tool/data), `slot = "release"`; reused unchanged from the change table so the author's capacity wait and missing-dependency behave as everywhere else. | `closed` → `drafting` |
| `decision` | `decision-service` | the one decision step. `needs-direction` from either work state lands here; a person answers (`direct`, `re-scope`, `withdraw`), exactly as the change table's decision does. | per the pinned decision policy |

**Slot handling:** `drafting` and `delivery-review` are ordinary work states that hold a lane
slot while the owner runs (as `building`/`reviewing` do); `waiting` and the person-owned wait give
the slot back (`slot = "release"`), matching the change table so the scheduler and escalation
behave identically. The initial state here is `drafting`, not a `planning` stage — a non-code task
has no dependency-set probe to run before it queues (its "dependencies" are a question and
sources, which the author resolves in `drafting`); if a project wants planning first, it adds a
`planning` stage the same way the change table has one, out of scope here.

**Every stop names its phase, the workflow version, and the rule (I112).** The non-code table is
pinned and versioned (`item_pin`, 0021), so each transition's ledger Event already carries the
table version; this design adds, to each non-code stop, the phase
(`drafting`/`delivery-review`) and — where a doctrine rule is in play — the rule id, the same way
the change workflow's review findings name their rule.

## Acceptance with no CI: "done = the acceptance artifact is accepted, then stop"

FIX-CHECKLIST Class 1 line 12 says, for the change workflow, "done means the acceptance tests
pass, then stop" — one build spent 92 minutes after its work was done. The change table encodes
that as `checking` reaching `green` and the review reaching `approved` before `merging`: done is
an observed external fact (CI is green), never the worker's self-report.

**The non-code analog is: done = the named acceptance artifact is reviewed and accepted, then
stop.** Concretely:

1. The spec of record for a non-code item carries, in its acceptance field, **the named
   acceptance artifact** — the finished memo with its sources, the runbook that was run with its
   output, the written piece against its brief — in place of the change workflow's user-flow
   acceptance *test*. (For ordinary asks this is produced by the spec stage, 283; the spec stage
   already requires "a user-flow acceptance" — for a non-code item that acceptance is the named
   artifact, not a test. Whether 283's planner emits a non-code-shaped acceptance is 283's
   concern, named below, not re-decided here.)
2. `drafting` does **not** advance on the author saying it is done. It advances to
   `delivery-review` on `drafted`, and the item reaches `delivered` only when
   `delivery-review` reaches `accepted`. The judge of "done" is the `delivery-reviewer` reading
   the artifact against the acceptance — a different principal from the author (the same
   author-is-not-reviewer separation the change table holds, `MODES` mapping `reviewing → review`,
   `src/sortyard/lane/worker.py:151`). This is the no-CI substitute for "advance only on observed
   state": the observed state is *a reviewer's recorded acceptance of a named artifact*, not the
   author's self-report.
3. There is **no green-test gate and no merge gate** to invent in its place. The deliverable is
   the artifact itself (saved as the item's work, layer 6 under layered persistence, #303);
   `delivered` is terminal with `lifecycle = "delivered"`, and nothing is merged. Inventing a
   `checking`/CI state here would be a fabricated gate for work that has no CI — explicitly
   refused.

The single bounded `revise` round (`delivery-review` → `drafting` → `delivery-review`) mirrors the
change workflow's one fix round: a reviewer's unaddressed acceptance point after one `revise`
round goes to a person (the decision), it is not looped forever.

## Doctrine review (design-first requires the review here)

- **One rule in one place:** this design defines the non-code workflow once as a second workflow
  family consuming 284's registry generalization, with one acceptance rule (done = the named
  acceptance artifact is accepted) in one place (the `delivery-reviewer` owner + the terminal
  `delivered`). It does **not** re-own the registry relaxation (284) and does **not** add a per-
  item non-code step. ✓
- **R5 (work is never discarded):** the author's artifact is the item's work, pushed/saved like
  any round's output; a `revise` round starts from the prior draft (the change workflow's "the
  next round starts from them"), not a blank page; a `needs-direction` stop records its reason and
  keeps the draft. For a *force-stopped* non-code run, saving the clean draft is the same
  R5-*Target* gated on R10 as for the change workflow (layered persistence #303) — this design
  holds R5-*Current* and advances toward Target, it does not claim Target. ✓
- **R7/R8/R9 (reviewer text stays with the item; findings are data; none dropped):** the
  `delivery-reviewer`'s acceptance points are the item's, read through its redacted findings path;
  a `revise` round answers them whole; an acceptance point still unmet after the one `revise`
  round holds for a person (R9), exactly as a change-workflow finding does. The reviewer's text is
  not squeezed into spec fields (R8). ✓
- **R2/R10 and the credential boundary (named explicitly):** a non-code job — research, writing —
  **must not touch model-credential slots or any credential store.** It needs no write credential
  (there is nothing to push to a protected branch), and the credential-isolation invariants
  (R1: exactly one chosen credential per job; R2: use is sealed evidence; R3: fenced writes) are
  about the *model* credential the job runs on, which the non-code job still resolves exactly like
  any job (`MODES[state]` drives credential choice, `worker.py:1740/1761`). **The boundary this
  design draws:** the non-code owners (`author`, `delivery-reviewer`) are *executor-class* and
  *reviewer-class* roles that run a model and write only their artifact and their findings; they
  are **never** granted a credential-slot write (sign-in/refresh/delete), and the "ops" task class
  in particular must route any real infrastructure credential need through the change/design
  workflow and its gates, **not** through this workflow. An ops task that would touch production
  credentials is a *risky* item and routes to the design workflow (284) by the same risk routing,
  before it ever reaches `drafting`. Naming this keeps "ops" from becoming a back door around R1–R3
  and R10. ✓ (boundary asserted; the enforcement that a non-code owner has no credential-slot write
  is a build-step assertion, below)
- **Pins (SY-DEC-040):** once the registry accepts a second workflow kind (284), the non-code
  table is pinned per item (`item_pin`, 0021) and replays on its admitted version, so adding it
  reaches new items only. The pinning mechanism is real today; what is new is the registry
  accepting a non-change table — which is 284's build, not this one's. ✓
- **Relationship to 283 and 284:** 283 turns an *ask* into a *spec*; 284 runs a *risky* item
  through *design* before change; 299 runs a *non-code* task through *draft → review → deliver*
  with no CI/merge. They are one rule each; 299 and 284 **share the registry-generalization
  mechanism (284 owns it) but not the table**. ✓

## What this pass builds vs. what remains (design-first honesty)

The agreed slice is **this design + its review**. The code slice it specifies, for follow-up build
items (after this design is agreed, and gated on 284's registry generalization):

0. **Prerequisite (not this item):** 284's registry generalization — relax the
   `checking`/`reviewing`/`fixing`/`merged` invariant in `definitions.py`/`states.py` so a table
   family declares its own states and terminals. Until it lands, a non-code table is refused by
   the registry; this item's build is blocked on 284's, not a second copy of it.
1. **The `noncode_states.toml` table** (`drafting` → `delivery-review` → `delivered`, plus
   `waiting`/`decision`), registered through the generalized registry with terminal `delivered`
   (`lifecycle = "delivered"`), pinned like the change table (new kind reaches new items only).
2. **The `author` and `delivery-reviewer` owners registered in the runtime** (`item.register`
   holds a worker to every owner the table names, `item.py:138–144`; and the `MODES` mapping gains
   the non-code states so a non-code job resolves its credential like any job, `worker.py:151`).
   The `delivery-reviewer` runs in review mode (author-is-not-reviewer).
3. **Acceptance = artifact-accepted:** `delivery-review` reaches `accepted` only on the reviewer's
   recorded acceptance of the named artifact against the spec's acceptance; `drafting` never
   self-advances to `delivered`. No CI/`checking` state is added.
4. **The credential boundary as an assertion:** a test/guard that a non-code owner is never granted
   a credential-slot write, and that an ops task needing a real infrastructure credential routes to
   the design/change workflow (284), not to `drafting`.
5. **The stop-naming:** each non-code stop records phase + workflow version + rule id.
6. **Tests:** a research/writing item runs `drafting → delivery-review → delivered` with no
   `checking`/`merging`; a draft the reviewer does not accept returns `revise` once, then holds for
   a person; `delivered` is terminal with `lifecycle = "delivered"` and nothing merges; a non-code
   owner cannot write a credential slot — each failing on the base where no non-code family exists.

**Remaining / not in this pass (named, not silently dropped):**
- **The registry generalization is 284's, not this item's.** This design depends on it and does
  not re-specify it. If the reviewer wants the generalization specified, that review belongs on
  284.
- **Risk routing of ops tasks** (which ops tasks are "non-code" vs. which are *risky* and route to
  design/change) rides the same structured `holds`/risk field and refuse/route gate that 284 and
  #280 name as still-unbuilt; until that lands, a non-code item is kept in this family only by its
  human `runner` tag, and an ops credential task is kept out of it by the same human tag. Named
  honestly, not assumed.
- **The author/reviewer adapters' authoring and judging quality** (how good the memo is, how well
  the reviewer judges "accepted") is an evals concern (#16), as 283's planner and 284's designer
  are.
- **Whether 283's spec stage emits a non-code-shaped acceptance** (a named artifact in place of a
  user-flow test) is 283's concern; this design states the shape it needs and leaves the planner
  change to 283.
