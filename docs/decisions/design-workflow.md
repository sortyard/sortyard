# Design: the design workflow (SORTYARD-284, `sy-workflow-design`)

- **Status:** built (SY-DEC-046): the change table with `designing` and `design-review` before the
  build, adopted per project (`follow: "design-stage"`); routing by the declared holds at the
  designer. DECISIONS.md SY-DEC-046 records where the build differs from this design.
- **Component:** PLATFORM-VISION #5, Workflow system. Today: "one workflow ('change') only."
- **Source:** FIX-CHECKLIST Class 2 — a named "design" workflow (design → design review against
  doctrine → change); security/credential/evidence items routed to it by rule; a design is "one
  rule in one place" and the review rejects per-case patches; an agreed design becomes a doctrine
  rule when it applies across items (R1–R10), added before admission, never inside a fix answer.
- **Problem evidence:** ANALYSIS-2026-12-09 Class 2 (5 Workflow, 13 Policy): risky items had no
  design phase; doctrine rules R1–R10 were re-derived per item inside held-review fix answers
  (hand actions 5–14, 12-08). This document *is* an instance of the workflow it describes.

## The one rule

**Risky work runs a second workflow — design → design-review → change — before any build, the
design review checks exactly one thing (is this one rule in one place?), and a design that is
agreed and applies across items becomes a doctrine rule added to RUNNER-DOCTRINE before admission,
never written inside a fix answer.** There is one design workflow, not a design step bolted onto
the change workflow per item.

## It is a workflow, not a per-item step — and the registry must first accept a second workflow kind

A workflow is a state table run by the one generic engine (`item.py` runs `item_states.toml`). Two
facts from the code bound this design (both from the review, both corrections to the first draft):

1. **I112/SY-DEC-040 authorize ONE family, customized per project — not a second parallel family.**
   DECISIONS.md: "I112 replaces [the 'second workflow family' condition]: one family customized per
   project is reason enough." So "a second table family" is the wrong frame.
2. **The registry today hard-codes the change workflow's shape.** `definitions.py` registers one
   state-table kind (`NAME = "item"`) and the loader REFUSES a table that drops or re-owns the
   guarded states `checking`/`reviewing`/`fixing` or the single terminal `merged`
   (`states.py`/`definitions.py` checks). A `design_states.toml` with design/design-review states
   and no `checking`/`fixing`/`merged` **would be refused as it stands.**

Therefore the design workflow is **a new workflow *kind* the definitions registry must be
generalized to accept** — relaxing the "every state table is the change table" invariant so a table
family can declare its own states and terminals — and that generalization is owned as the first
build step of this item (below), not assumed. Once the registry accepts it, the design workflow is
a table pinned per item at admission exactly as the change table is (`item_pin`, migration 0021;
pinned tables replay on their admitted version, so a new family reaches new items only). Its states,
each the standard shape (owner, limit, default, outcomes; `slot = "release"` where it holds no lane
slot):

| State | Owner | Does | Outcomes |
|---|---|---|---|
| `designing` | `designer` | produces a design doc: the one rule, where it lives, the cases it covers, the doctrine it touches, what it does NOT change | `designed` → `design-review`; `needs-direction` → decision |
| `design-review` | `design-reviewer` | checks the design against doctrine and the **one-rule-in-one-place** test; rejects a per-case patch | `approved` → `change`; `revise` → `designing` (one bounded round, like the change workflow's fix round); `to-doctrine` → decision (the design proposes a new/changed R-rule) |
| `change` | the change workflow | the agreed design is built, reviewed and merged by the ordinary change table | its own terminal states |

**Every stop names its phase, the workflow version, and the rule (I112).** Because the table is
pinned and versioned, each transition's ledger Event already carries the table version; this design
adds, to each design-workflow stop, the phase (`designing`/`design-review`) and the doctrine rule
id it turned on (e.g. "held on R4"), so a stop is never an unexplained halt — the same way the
change workflow's review findings name their rule.

## Routing risky items in, by rule (not by a person's call)

Correction from the review: `sy-route-risky-to-local` (#280) is **not shipped** — PR
sortyard/sortyard#326 is open, and admission has **no** risk-routing or `holds`-based refusal today
(the only `runner: platform` gate is `consistency_reasons`, which checks for CASE/OUT OF SCOPE
entries only). So **today a risky item is kept off the queue only by its human
`runner: local-agent` tag** (REGISTRY-REBUILD), not by admission — and a risky item with no such tag
can reach build unrouted. Two builds close this, in order:

1. **#280's refuse gate** (shortlist, ahead of this item): admission refuses a `runner: platform`
   spec that declares a doctrine `holds`/risk, reason "needs local-agent". This needs a **structured
   `holds`/risk field** in the spec that admission reads — today "Holds: R1, R4" is prose in the
   spec, not a modeled field, so the structured field is itself part of #280's build. Keying on the
   structured field (not prose keywords) is what makes the routing sound (no false route of a benign
   item).
2. **This workflow's relaxation**: once the design workflow kind exists (above), #280 **relaxes**
   from refuse to route — admission pins a risky item to the design workflow instead of refusing it.

So the Class 2 "by rule, not by a person's call" is reached only when BOTH land; until then it is the
human tag. The design names this honestly rather than assuming a refuse-gate that isn't built.

## A design is "one rule in one place" — the review enforces it

The `design-reviewer` owner checks, against doctrine and the design doc:
1. **One rule, one place:** the design names a single rule and the single place it lives (a doctrine
   rule, one module, one owner). A design that is a list of per-case patches is rejected with
   `revise` and the reason "not one rule in one place" — the exact failure mode the analysis found
   (rules re-derived per item).
2. **Doctrine-consistent:** the design does not contradict R1–R10; where it needs a rule that is
   not yet doctrine, it proposes it (outcome `to-doctrine`), and the rule is added to
   RUNNER-DOCTRINE by the lead **before admission of the items that rely on it**, never invented
   inside a fix answer (R-rules "are never invented inside a fix answer").
3. **Scope named:** the design states what it does NOT change (so a reviewer and a builder can see
   the boundary) — the same discipline as a spec's out-of-scope list (283).

## Doctrine review (design-first requires the review here)

- **One rule in one place:** this design defines the design workflow once as a new workflow kind,
  and the doctrine-promotion path once (agreed design → RUNNER-DOCTRINE before admission). It does
  not add a per-item design step. ✓ (This doc, reviewed by an adversarial reviewer with one fix
  round, is itself an instance of `designing` → `design-review`.)
- **R7/R8/R9 (findings stay with the item; are data; none dropped):** the design review's findings
  are the item's, read through its redacted path; a `revise` round answers them whole; a
  security/data-loss design finding still open after the one `revise` round holds for a person
  (R9), exactly as the change workflow's fix round does. ✓
- **Advance only on observed state:** routing is a function of a *structured* `holds`/risk field
  that #280 must add (today `holds` is prose, so the soundness argument depends on that field being
  modeled — named in #280's build); the review outcomes are a function of the design doc + doctrine,
  not a self-report. ✓ (conditional on the structured field)
- **Pins (SY-DEC-040):** once the registry accepts a second workflow kind, the design table is
  pinned per item (`item_pin`, 0021) and replays on its admitted version, so adding it reaches new
  items only. The pinning mechanism is real today; what is new is the registry accepting a non-change
  table (build step 1). ✓
- **Relationship to 283:** 283 (spec stage) turns an *ask* into a *spec*; 284 (this) runs a *risky*
  item through *design* before change. An item can do both: spec stage → (risk routing) → design
  workflow → change. They are one rule each; neither subsumes the other.

## What this pass builds vs. what remains (design-first honesty)

The agreed slice is this design + its review. The code slice it specifies, for follow-up build
items (after this design and 283's are agreed):

0. **Prerequisite (not this item):** #280's refuse gate + the structured `holds`/risk spec field
   (shortlist, ahead of this). Until it lands, risky items are routed only by the human
   `runner: local-agent` tag.
1. **Generalize the definitions registry to accept a second workflow kind** — relax the "every
   state table is the change table" invariant (the hard-coded `checking`/`reviewing`/`fixing`/
   `merged` requirement in `definitions.py`/`states.py`) so a table family can declare its own
   states and terminals. This is the load-bearing new work and the real prerequisite inside this
   item.
2. The `design_states.toml` table + `designer` / `design-reviewer` owners registered in the runtime,
   pinned like the change table (new kind reaches new items only).
3. The `#280` relaxation: admission routes a risky item to the design workflow instead of refusing
   (keyed on the structured `holds`/risk field). Gated on steps 1–2, so #280 stays "refuse" until
   the design workflow exists — no window where a risky item is routed to a workflow that isn't there.
4. The stop-naming: each design-workflow stop records phase + workflow version + rule id.
5. The `to-doctrine` path: a decision outcome that surfaces a proposed R-rule to the lead for
   addition to RUNNER-DOCTRINE before the dependent items are admitted (a person step by design —
   doctrine is not self-amended).
6. Tests: a risky item is routed to the design workflow (not refused); a per-case-patch design is
   rejected `revise`; an approved design proceeds to `change`; a stop names its phase+version+rule.

**Remaining / not in this pass (named):**
- **The designer adapter's authoring quality** (how good the design is) is an evals concern (#16),
  as with 283's planner.
- **Self-amending doctrine is explicitly out of scope and refused:** a design never writes
  RUNNER-DOCTRINE itself; `to-doctrine` routes to a person. This is a deliberate guard, not a gap.
- **The non-code workflow** (sy-workflow-noncode / #299) is a separate family; this design is for
  code-change design, and the two share the family mechanism but not the table.

## Narrowed routing and a loop that ends (sy-design-routing-narrow, 2026-12-20)

Owner I148 ("question every rule"; a rule stays only if its payoff beats the delivery risk it
creates), on 7 days of data: 27 items spent about 45 h in design, 17 of them withdrawn, and the
loop did not converge (I112). Two changes:

- **Only credential and sandbox items are designed first.** The designer routes an item to a
  design Job only when its holds include R1, R2, R3 or R10 (`admission.design_holds`). An item
  holding only other rules (R4, R9 ...) passes `designing` as `not-risky` and builds directly,
  held to the doctrine in its brief. A repeat finding on such an item is never designed: it
  stops `needs-direction` for a person, person-only, with the repeated finding kept.
- **A second unagreed review ends the loop.** The revise of the last design round stops
  `unagreed` for a person once, marked person-only: no policy, item default or table answers it,
  so no third design round runs automatically. A person's `continue` or `direct` is unchanged.
  The rounds are counted from the item's history (the design reviews that asked for a revision
  since its last build or a person's `direct`), so a capacity wait or a designer dispatched
  again never resets them. The stop carries both reviews as references (`reviews`, oldest
  first: item, the review's dispatch, its objection's index and kind, and the link
  `/items/{id}/findings`), which resolve through the item's redacted findings path: it lists each
  design review as a `design-review` round of that dispatch, its objection its one finding, of
  kind `design-review`, with its full text redacted as every finding's is (credential-shaped
  text masked). The objection is the review run's ordinary findings result (one finding,
  kind `design-review`), carried as a code review's findings are: whole on the termination
  message, or named by its whole result's digest and read back whole from the Job's kept log,
  a person's when it cannot be; never cut. No kernel note copies it onto a dispatch log.
  The stop (`getItem`'s `stop`) links those findings (`findings`), never a review's
  dispatch log (`log` is null); dispatch logs are served as for every Job. The objection's text is
  never on the spec a worker gets nor in the item's other reads (R7); the next design round gets
  it only in a findings-as-data section of its brief (R8). Its stay closes as a
  `design-disagreement`, not a pipeline fault.
