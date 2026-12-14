# Design: the spec stage (SORTYARD-283, `sy-spec-stage`)

- **Status:** built (2026-12-14, DECISIONS.md SY-DEC-045). The build differs in one place:
  `specifying` follows the scheduler's grant and holds the lane slot (see SY-DEC-045).
- **Component:** PLATFORM-VISION #12, Planner. "Specs are written by the lead or a builder by
  hand" today.
- **Source:** FIX-CHECKLIST line 8 — "A spec stage turns an ask into a spec of record with named
  cases, an out-of-scope list and a user-flow acceptance, before any build."
- **Problem evidence:** ANALYSIS-2026-12-09 Class 1 (12 Planner, 5 Workflow). Two console-view
  stalls and the lead's own feasibility slip came from asks that were built before they were
  specs. The admission checks sy-spec-check-feasibility (#277) and sy-spec-check-consistency
  (#278) now *refuse* a bad spec at admission; this ticket is the stage that *produces* a good one
  so an ask is never built directly.

## The one rule

**An ask becomes a spec of record in one place — a workflow stage with one owner — before any
build, and the build only ever sees the spec of record, never the raw ask.** The spec of record
is exactly the five-part shape the admission checks encode (the normative source is the code:
`spec_reasons` for the outcome and named user-flow acceptance test, `consistency_reasons` for
named cases + an out-of-scope entry; REGISTRY-REBUILD is commentary): named cases, an out-of-scope
list, a user-flow acceptance test, a `Holds:` line where doctrine applies, and a feasibility note.
The planner produces it, and **the spec-stage write path itself runs all three checks
(`spec_reasons` + `consistency_reasons` + `feasibility_reasons`) on what it emits** before it
advances. This keeps the producer and the validator as one rule, not two competing definitions of
"a good spec".

> **Review correction (one fix round, 2026-12-10):** the first draft said the spec of record would
> be stored "as `amendItem` already writes" and that reusing `latest_input` needed "no change to
> the read path". That is wrong and would open the very hole this stage closes: `amendItem` →
> `handlers.amended_inputs` runs **only `admission.spec_reasons`** on an amended spec, not
> `consistency_reasons` or `feasibility_reasons`. So a spec written through the plain amendment
> path could reach `admitted`→`building` (which reads `latest_input`) having passed only one of
> three checks. The spec stage therefore does NOT reuse `amendItem`'s validation — it runs all
> three checks on its own output (below). This is the load-bearing fix from the design review.

## How it fits the existing architecture (no new mechanism invented)

The workflow is a state table (`item_states.toml`); adding a stage is a new state with an owner,
a limit, a default and outcomes (DECISIONS.md SY-DEC-040; the I116 amendment: "The stage is a
state of the project's table … a state with an owner, a limit, a default and outcomes"). The
spec stage is that shape, reusing three things that already exist:

1. **A new state `specifying`**, owner `planner`, carrying `slot = "release"` so it holds no lane
   slot. In the shipped table (`item_states.toml`, level 9) the initial state is `planning`
   (`initial = true`, `slot = "release"`; it *replaced* `preflight`, which survives only in frozen
   test tables). `specifying` becomes the **new initial state** for a project that adopts it, and
   its one non-decision exit leads to `planning`. The loader rule (states.py) lets a
   `slot = "release"` state lead only to a decision, a queue state, or another release state, so
   `specifying`'s `next` is exactly `{ specified → planning, needs-spec → decision,
   infeasible → decision }` — all three satisfy the rule. Limit and default are table data; the
   default on limit is `needs-spec` (a decision, below), never a silent build.
2. **The spec of record is stored as an item input version** in the append-only
   `sortyard.item_input` table (migration 0022). The ask is input version 1 (`spec` with an `ask`
   key, or a thin outcome); the spec of record is the next version, carrying `cases`,
   `out_of_scope`, `acceptance`, `holds`, `feasibility`. `Items.spec` / `latest_input` already read
   the latest version, so the worker reads the spec of record with no change to its read path —
   **but the write is the planner owner's, which validates before it writes (item 3), NOT the
   `amendItem` handler (whose validation runs only `spec_reasons`).**
3. **The planner runs all three admission checks on its own output before `specified`.**
   `admission.spec_reasons` (named user-flow acceptance test, outcome),
   `admission.consistency_reasons` (named cases + an out-of-scope entry) and
   `admission.feasibility_reasons` (every `op:`/`field:` reference exists or is added) are run
   against the emitted spec of record inside the spec-stage write path. Only all-clear yields
   `specified`; any reason yields `needs-spec`/`infeasible`. The loop is closed because the stage
   enforces the checks itself, not by assuming a downstream handler does.

   **Scope caveat (from the review):** `consistency_reasons` returns nothing for a spec that is not
   `runner: "platform"`, and it only checks the *presence* of named cases + an OUT OF SCOPE entry —
   it does NOT check whether a case *contradicts* the out-of-scope list. admission.py's own comment
   says that contradiction is "a planner judgment (sy-spec-stage), not checked here." So the
   case-vs-out-of-scope **contradiction check (FIX-CHECKLIST line 10) is new work this stage owns**,
   not something `consistency_reasons` already does; and the presence guarantees hold only for
   `platform`-runner specs. The build item must add the contradiction check in the planner owner.

## The owner adapter

`planner` is an owner adapter (code + a release, as section 2 says of every owner; I116). Its
one call, given an item in `specifying`, resolves to one of these outcomes — a pure state
function over observed input, never a guess:

| Outcome | When | Next |
|---|---|---|
| `specified` | the stage produced a spec of record that passes `spec_reasons` + `consistency_reasons` + `feasibility_reasons` | `planning` (then the queue) |
| `needs-spec` | the ask is open-ended (a guard with no finite list of cases, like D2), ambiguous, or the stage could not converge within its limit | a **decision** (owner-answered): `re-scope` (a person's words → back to `specifying`), `direct` (a person supplies the spec of record), `withdraw` |
| `infeasible` | the ask relies on a field/interface that does not exist and is not added in the same item | the same decision, so a person re-scopes or withdraws; never a silent build |

`needs-spec` and `infeasible` both route to a person by rule (they are the planner's "I will not
build this blind"), which is what the two console-view stalls needed. No outcome leads to
`building` except `specified`, and `specified` is gated by the planner running all three checks on
its own output, so **a build is reachable only through a validated spec of record.**

**Table causes and answers (concrete, not invented):** `specifying` is an owner state, so its stop
on `needs-spec`/`infeasible` enters the table's `decision` state exactly as the planner's existing
`unknown-need` does (preflight.py). The build item defines the decision cause and its answer list
in the table (`[states.decision.answers]`) — the natural reuse is the existing decision answers
`re-scope` and `direct` (both `@fix` in the shipped table) plus `withdraw`; `needs-spec` and
`infeasible` share that cause and list. The point for this design: these are table data the build
item adds, NOT answers that already exist for a `specifying` cause today.

### Open-ended specs are refused with the reason (FIX-CHECKLIST line 11)

"Open-ended specs (a guard with no finite list of cases, like D2) are refused with the reason,
rather than admitted." The planner recognises an open-ended ask as one whose cases cannot be
enumerated (no finite named-case set) and returns `needs-spec` with that reason as the decision's
`policy.detail`. Note this guarantee is the planner's own, written in the owner: a `cases: []` spec
is only refused by `consistency_reasons` when `runner: "platform"`, so the stage cannot lean on
that check for a non-platform ask — the stop is the planner's rule. The reason is the stop, not a
silent failure.

## Doctrine review (design-first requires the review here)

- **One rule in one place (the 284 review principle, applied to this design):** the five-part
  spec *shape* is defined once — by `spec_reasons` + `consistency_reasons` + `feasibility_reasons`
  — and the planner runs those same functions on its output. This design adds no second shape
  definition. The one genuinely new rule it adds (the case-vs-out-of-scope contradiction check,
  FIX-CHECKLIST line 10) lives in exactly one place: the planner owner. ✓
- **Advance only on observed state (INTENDED-USE):** every planner outcome is a function of the
  stored input and the admission checks' result, never of a self-report that the spec "looks
  good". ✓
- **No finding dropped / no work discarded (R9/R5):** a `needs-spec` or `infeasible` stop records
  its reason on the item's timeline (the decision's `policy.detail`) and keeps the ask input
  version; re-scoping appends a new version rather than overwriting. ✓
- **Pins (SY-DEC-040):** a `specifying` state added by a later table version reaches new items
  only; items admitted under a table without it are unaffected (the I116 pinning rule). ✓
- **Doctrine routing (Class 2):** this design does NOT itself route risky items — that is
  sy-route-risky-to-local (#280, a shortlist entry **still unbuilt**: PR sortyard/sortyard#326 is
  open; admission has no risk-routing today) and sy-workflow-design (284). Today a risky item is
  kept off the queue only by its human `runner: local-agent` tag (REGISTRY-REBUILD), not by
  admission. The spec stage runs for ordinary asks; when #280 lands, a risky ask routes before it
  would reach `specifying`. Noted so 283 and 284 stay one rule each.

## What this pass builds vs. what remains (design-first honesty)

Per the brief, build only what the agreed design specifies in this pass. The agreed slice is this
design document and its review. The **code** slice it specifies — and what a follow-up build item
(`sy-spec-stage-build`, platform, after this design is agreed) should implement — is:

1. The `specifying` state + `planner` owner registered in the runtime (runtime.py `build`), added
   as a new table version so it reaches new items only (pins; running items untouched); `specifying`
   is the new initial state leading to `planning`, `slot = "release"`.
2. The spec-of-record input shape written as an `item_input` version **by the planner owner**, read
   by `latest_input`. The owner runs all three checks (`spec_reasons` + `consistency_reasons` +
   `feasibility_reasons`) before writing/advancing — it does NOT go through `amendItem`, which runs
   only `spec_reasons`. (This is the review's blocker fix.)
3. The case-vs-out-of-scope **contradiction check** in the planner owner (new work; not covered by
   `consistency_reasons`), and the open-ended-ask refusal, both as the planner's own rules.
4. The three outcomes, with `needs-spec`/`infeasible` → a new `decision` cause + answer list in the
   table (`re-scope`/`direct`/`withdraw`).
5. The planner adapter that drafts the spec of record (the agent-side spec authoring) — the one
   genuinely new piece of work, and the one that should be a platform build once this shape is
   agreed, since it is an ordinary code change against a fixed interface.
6. Tests: a spec-stage test that an open-ended ask returns `needs-spec` with the reason, an
   infeasible ask returns `infeasible`, a contradicting case/out-of-scope returns `needs-spec`, and
   a well-formed ask emits a spec of record that passes all three admission checks — the user-flow
   acceptance, failing on the base where no `specifying` state exists.

**Remaining / not in this pass:** the planner adapter's authoring quality (how good the drafted
cases are) is an evals concern (component 16), not settled here; the ask-intake surface (how an
ask enters as input version 1) overlaps sy-notify-answer-api (#324) and the console, and is left
to those.
