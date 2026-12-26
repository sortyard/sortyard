# 2. Orchestration

**Checked against:** sortyard `c8cd61d4` (2026-12-10). **State:** partial.

## What it owns

Scheduling work across items and lanes: one durable engine workflow per item, lane slots,
`blocked_by` dependencies, ranking, per-state limits and retries, and the observer loop that
polls every open stay for its outcome.

## Surface

- **API:** `admitItem`, `admitBacklogEntry`, `amendItem` (queued items only), `requestItemChange`;
  reads `getProjectQueue`, `getPickupPreview`, `listItems`, `getItem`, `getItemTimeline`,
  `listItemRuns`, `listProjectAsks`. There is no queue or claims API for items (`claimTask`
  belongs to the older Task model). The lane CRUD operations (`listLanes`, `createLane`, …)
  serve an older lane document store that the kernel does not read.
- **Tables:** `item`, `item_spec` (write-once), `item_link`, `item_slot`, `item_pin`,
  `item_input`, `event`, `audit_log`.
- **Events:** one ledger event per transition (`event_for`, [`kernel/ledger.py:110`](../../../src/sortyard/kernel/ledger.py#L110)) with a
  lifecycle kind: `released`, `handback`, `readiness_hold`, `readiness_cleared`, `merged`;
  escalation events separately ([`Ledger.escalate`](../../../src/sortyard/kernel/ledger.py#L255)).
- **Config:** `SORTYARD_ENGINE_TARGET`, `SORTYARD_ENGINE_NAMESPACE`, `SORTYARD_LANES_DIR`,
  `SORTYARD_OBSERVER_INTERVAL_SECONDS` (default 15); chart `engine.enabled`, `kernel.enabled`,
  `kernel.lanes`, `kernel.observerIntervalSeconds`. Lane file keys `slots` (default 1),
  `check-limit`, `bases`, `projects`, `acceptance` ([`kernel/lane_example.toml`](../../../src/sortyard/kernel/lane_example.toml)).

## How it works today

- **Engine.** Temporal, imported only inside [`engine/`](../../../src/sortyard/engine/__init__.py) (SY-DEC-007), task
  queue `sortyard`. Owner and record steps retry until they succeed; the decision step gets one
  attempt; each step has a 60 s timeout. The engine server runs on the same Postgres
  ([`charts/sortyard/templates/engine.yaml`](../../../charts/sortyard/templates/engine.yaml)).
- **One workflow per item.** [`item_workflow`](../../../src/sortyard/kernel/item.py#L644) loops over stays: record the
  transition, call the state's owner under the stay's limit, wait for the outcome signal, the
  probe or the limit; at the limit apply the table's default
  ([`_apply_default`](../../../src/sortyard/kernel/item.py#L275)). Retries per state are in the table (building 1,
  reviewing 2, merging 3).
- **Scheduler.** [`Scheduler`](../../../src/sortyard/kernel/scheduler.py#L152) owns `admitted`. It grants a slot only
  when every blocker has merged under its own pinned table and the lane has a free slot. Ranking
  is held-first: the item the most others wait on, then admission order. Only the top-ranked
  item is granted, as an `item_slot` row under the advisory lock `lane:<name>`. A blocker that
  ends withdrawn raises a `blocker-withdrawn` open question.
- **Slots back.** States marked `slot = "release"` (planning, waiting, escalated) and terminal
  states give the slot back; work a person sends on from such a state queues again.
- **Observer.** [`kernel/observer.py`](../../../src/sortyard/kernel/observer.py) polls each open stay's owner every interval and sends the
  outcome. There are no webhooks.
- **Owners** are registered at start ([`lane/runtime.py`](../../../src/sortyard/lane/runtime.py)); the kernel refuses to start if a
  state's owner is missing.
- **One kernel.** The kernel Deployment is one replica with `Recreate`, so only one observer runs.

## Built versus vision

- **No drain or pause switch.** Nothing stops new dispatches while letting running work finish
  (SORTYARD-290 `sy-operator-drain`).
- **No budget gate.** The scheduler does not look at spend (see [15](15-budget-and-capacity.md)).
- **Installs are outside.** An item's workflow ends at `merged`; following `main` and installing
  is the estate follower ([Operations](../operations.md#the-follower-and-pins)), not this repo.
- **Worker changes.** A change to `services/worker.py` needs a new estate worker image before it
  can be installed (SY-DEC-044); the build works, but the package must be public
  ([Where we are](../where-we-are.md)).
- **A known window:** if the kernel restarts between Helm's ConfigMap and Deployment updates, a
  Job can pair with the other release's worker (SORTYARD-291).

## Doctrine

R4: a merged or withdrawn item's Jobs are collected before its end is recorded, with no give-up
([`Launcher.collect_all`](../../../src/sortyard/lane/worker.py#L2397), called from the record step). R6: every owner call carries the stay's deadline.

## Decisions and board

- SY-DEC-007 ([`workflow-engine.md`](../../decisions/workflow-engine.md)), SY-DEC-009, SY-DEC-016,
  SY-DEC-017, SY-DEC-019, SY-DEC-021, SY-DEC-031, SY-DEC-040 (held-first ranking), SY-DEC-044.
- Board: SORTYARD-290 `sy-operator-drain`, SORTYARD-293 `sy-install-as-merge`, SORTYARD-291
  `sy-worker-from-kernel-release`, SORTYARD-334 `sy-job-definitions-triggers`.
