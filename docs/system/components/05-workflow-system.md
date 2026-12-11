# 5. Workflow system

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** partial (one workflow).

## What it owns

The declarative definition of how an item moves: the **state table** (states, owners, limits,
defaults, outcomes, retries, which states give back the slot) and the **decision policy** (who
may answer which stop, and what the system answers by rule), plus the one generic interpreter
that runs any version of them.

## Surface

- **Definitions:** [`kernel/item_states.toml`](../../../src/sortyard/kernel/item_states.toml) (version 9, the "change" workflow), loaded by
  [`kernel/states.py`](../../../src/sortyard/kernel/states.py); [`kernel/decision_policy.toml`](../../../src/sortyard/kernel/decision_policy.toml), loaded by [`kernel/policy.py`](../../../src/sortyard/kernel/policy.py). Both
  are versioned and adopted through the [definitions registry](18-definitions-registry.md) and
  pinned per item at admission.
- **Table keys:** `owner`, `limit`, `default`, `reason`, `next`, `slot`, `probe`, `history`,
  `review`, `progress`, `not-by-table`, `always-person`, `answers`, `lifecycle`, `running`.
- **Policy rules** match on `state`, `cause`, `outcome`, `action`, `request`, `role`, `kind`,
  `via`.
- **API:** `requestItemChange` (answers), and the definition operations of component 18. The
  console's Settings › Workflows page reads, checks and adopts versions.

## How it works today

- **One workflow.** Every item runs the "change" table: planning → admitted → building →
  checking → reviewing → (fixing → checking-after-fix) → merging → merged, with the waiting,
  decision and escalated states around it. The states and their meanings are on
  [An item's life](../item-life.md#the-states).
- **Pinned.** An item runs to its end on the table and policy versions it was admitted with,
  whatever is adopted later; older rules levels are replayed as the code held them.
- **Decisions** ([`item_workflow`](../../../src/sortyard/kernel/item.py#L644)): the answer is the pinned policy's, else
  the item's own default, else the table's. A question the table has already answered once,
  or a cause or outcome listed in `not-by-table`, may not fall back to the table's answer and
  escalates. A cause listed in `always-person` (`no-progress`, `output-unavailable`) goes to a
  person even when the policy has an answer.
- **Fix rounds** are not counted (SY-DEC-034). The fix states carry history (20 entries of up to
  1000 characters). A fix that changes nothing answers `no-change` → decision. A recheck that
  fails again on the same head goes to a decision with cause `no-progress` (#323). The table
  format also has a general repeat-head guard (a state's `progress` entry), but the shipped
  version 9 table sets it on no state, so it is not active today.
- **One full review per item** (SY-DEC-024, SY-DEC-043). A later review reviews only the diff:
  after a fix round it may only approve or hold on the earlier findings
  ([`fix_diff_bounded`](../../../src/sortyard/lane/worker.py#L1283)); on commits after an
  approval it gives an ordinary verdict. Commits no review saw send the item back for a diff
  review before merge. The older verify round against recorded findings, where grave findings
  block ([`_verified`](../../../src/sortyard/kernel/item.py#L307)), runs only for items pinned
  to older tables.
- **Grave findings:** closing a security or data-loss finding needs the admin role; an
  unsettled grave finding goes to a person.

## Built versus vision

The vision asks for many declarative workflows (phases, gates, stops, limits) per item type.
Today there is one. Designs of record, none built:

- the **design workflow** (design → design review against doctrine → change; risky items
  routed by rule): [`design-workflow.md`](../../decisions/design-workflow.md), SORTYARD-284;
- the **non-code workflow** (research, ops, writing; done is an accepted artifact):
  [`workflow-noncode.md`](../../decisions/workflow-noncode.md), SORTYARD-299;
- the **spec stage** before build: [`spec-stage.md`](../../decisions/spec-stage.md),
  SORTYARD-283.

Until the design workflow exists, risky platform items are meant to be refused at admission
with `needs-local-agent` (SORTYARD-280, PR #326, open). Stops do not yet name their phase,
workflow version and rule in one place, as FIX-CHECKLIST asks.

## Doctrine

R9: an unsettled grave finding is `not-by-table` (to a person); an unreadable result goes to a
decision; a held fix-diff review escalates.

## Decisions and board

- SY-DEC-015 (the table answers once), SY-DEC-016, SY-DEC-019, SY-DEC-024, SY-DEC-034,
  SY-DEC-040 (state machines as adopted definitions), SY-DEC-041, SY-DEC-043 (one-pass).
- Board: SORTYARD-284, SORTYARD-299, SORTYARD-280, SORTYARD-334.
