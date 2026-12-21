# 12. Planner

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** not built; the admission gate
and the backlog exist.

## What it should own

Turning an ask into a spec of record and a job graph: named cases, an out-of-scope list, a
user-flow acceptance, a feasibility check, and whether design is needed first.

## What exists today

Specs are written by hand. What Sortyard has is the gate a spec must pass, a backlog that holds
specs before the gate, and the planning state that probes needs.

### Surface

- **API:** `admitItem` (admin, operator, grooming-agent); `listBacklog`, `createBacklogEntry`
  (also filer), `getBacklogEntry`, `updateBacklogEntry`, `rankBacklogEntry`,
  `dropBacklogEntry`, `admitBacklogEntry`; `amendItem`; reads `getProjectQueue`,
  `getPickupPreview`, `listProjectAsks`.
- **CLI:** `sortyard-backlog` (add, list, rank, admit, drop), an API client
  ([`services/backlog.py`](../../../src/sortyard/services/backlog.py)).
- **Tables:** `backlog_entry` (open, admitted or dropped; ranked), `item_spec`, `item_input`
  (write-once versions), `item_link`.

### The admission gate

[`admission.check`](../../../src/sortyard/kernel/admission.py#L315) returns every reason a spec fails; the API answers
422 with all of them (409 `different_item` for a reused id):

| Check | Reasons | Where |
|---|---|---|
| Spec shape (refused): an acceptance entry naming a test file; a spec naming no runner is admitted on its lane's default runner (the lane file's first `runners` entry), written into the spec, with the warning `no-runner: took the lane default <runner>` (sy-runner-defaults-from-lane) | `no-acceptance-test` (I123) | [`admission_spec_reasons`](../../../src/sortyard/kernel/admission.py) |
| Warnings, never refusals (sy-admission-checks-warn, I148): no `outcome`; an acceptance entry without a name; an acceptance `user-flow` that is not `true`; feasibility (#321: `op:<operationId>` must be a served operation, `field:<Schema>.<prop>` must exist, `adds:<x>` is taken as added); for `runner: platform`, a `CASE` entry, an `OUT OF SCOPE` entry and no case quoting an excluded term. Shown as `warnings` on the backlog entry and in the build and fix briefs (at most 20, each cut to 300 characters); a feeder refusal recorded for these kinds alone no longer stands | `no-outcome`, `unnamed-acceptance`, `malformed-acceptance`, `bad-feasibility`, `infeasible-ref`, `no-named-cases`, `no-out-of-scope`, `case-contradicts-scope` | [`warnings`](../../../src/sortyard/kernel/admission.py) |
| Everything else: id and base are branch-safe; project, milestone, risk tier, lane, lane base, scope and projects fit; needs are declared; `blocked_by` resolves; `replaces` names an ended, unmerged item | various | [`check`](../../../src/sortyard/kernel/admission.py#L315) |

What passes is written by [`admit`](../../../src/sortyard/kernel/admission.py#L393) in the caller's transaction, with
the item pin.

**Gaps in the gate:**

- **No contradiction check** between cases and the out-of-scope list; the code defers it as a
  planner judgment (SORTYARD-278, Todo). Those contradictions caused two console-view stalls.
- **No `needs-local-agent` refusal** yet for risky platform specs (SORTYARD-280, PR #326 open).
- **An amended spec** (`amendItem` or a `change-spec` answer) passes only the shape check, not
  feasibility or the bounded-spec check, so an amendment can bring in a spec admission would
  have refused.

### The planning state

`planning` is the first state; [`Planner.plan`](../../../src/sortyard/kernel/preflight.py#L525) probes the needs the
lane declares and sends the item to the queue, to `waiting`, or to a decision for an undeclared
need. It plans no spec and no graph; the only graph is `blocked_by` links.

### Other ways items appear

A `defer` answer admits a follow-up item blocked by its source; the findings filer files open
findings of merged items as backlog entries ([17](17-connectors-and-events.md)); the red-main
observer admits triage items ([4](04-synthetics.md)).

## Built versus vision

The gate and the backlog are built; the planner is not. The spec stage is a design of record:
[`docs/decisions/spec-stage.md`](../../decisions/spec-stage.md) (SORTYARD-283). Lanes starving
for ready work, which the vision puts here, is still handled by people.

## Decisions and board

- SY-DEC-021 (the backlog), SY-DEC-039 (items, backlog entries and Tasks), SY-DEC-040
  (I116: dependency planning as an upfront stage; I117 amend-in-place and scope), SY-DEC-010.
- Board: SORTYARD-277 (feasibility, done), SORTYARD-278 (consistency, Todo), SORTYARD-280
  (In Review), SORTYARD-283 (spec stage).
