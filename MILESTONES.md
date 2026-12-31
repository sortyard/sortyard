# Sortyard — Milestone Map

> Governing scope: [SY-DEC-005](DECISIONS.md#sy-dec-005) (2026-11-23 amendment) — the workflow
> kernel plus the tracker view, Postgres only — as adopted as the product's architecture by
> [SY-DEC-036](DECISIONS.md#sy-dec-036) (2026-12-04): deterministic orchestration, state
> transition, acceptance, and accounting around non-deterministic workers. The
> [ecosystem requirements baseline](docs/requirements/README.md) is reference. This map is the
> forward plan from 2026-12-04; the Phase 0–6 map it replaced is kept as provenance at the end
> of this file and in git history.

Substrate: the core stores to Postgres only per SY-DEC-005. Temporal is the durable-execution
layer, behind `src/sortyard/engine/_temporal.py` only (SY-DEC-007). Workers are Kubernetes Jobs
(`src/sortyard/lane/jobs.py`). Tracking is the Sortyard kernel itself (project `sortyard`,
workspace `ws-estate`); the Plane SORTYARD board is history. Item ids below are kernel item ids;
an item's spec is the filing of record.

## The platform gate (applies to every phase after Phase A)

Intent I105 (2026-12-03) records the delivery lane running slower than the legacy platform:
15 items merged against 76 escalations in 72 hours, bottlenecks unknown. Per SY-DEC-036, a
phase after Phase A opens when the Sortyard delivery workflow has run 24 consecutive hours
with zero hand-back events and zero stall events in the ledger, in a window during which
the lane was active — at least one item dispatched; an idle lane does not pass. There is no
merge-count minimum and no other calendar condition.

The two event classes are defined against the kernel's state table, which has no hand-back
transition and no ownerless state. A hand-back event is an item that was dispatched into
work and then left work without its outcome — by escalation, or by ending with no change —
where the recorded cause is an environment or access failure: a prerequisite the item
needed was not there when the work ran. The class is defined over items and their recorded
causes, not over any kind of work product — it applies the same whether the item's outcome
is a code change, a document change, or anything else its workflow defines — and it is the
class preflight exists to catch before dispatch. (In the legacy conductor this was
drive.py's hand_back() to the self-heal lane; the kernel has no such transition, so the
count is taken over escalation causes and no-change outcomes in the ledger.) A stall event
is an item passing a state limit without its recorded default firing, or a lane slot held past the
limit of the Job holding it; the state table is validated so every non-terminal state has
an owner, a limit and a default, so an unbounded stall is excluded by construction and what
is counted is limit overrun without the default.

Limits and defaults are properties of each workflow's state table, which is data, so the
clean-window rule is stated per workflow: it is recorded here for the Sortyard delivery
workflow, and other projects state theirs in their own workflow definitions. The rule is
stated against the state machine as it fully lands — state tables as persisted, versioned
definitions. Today the kernel runs one delivery state table (`kernel/item_states.toml`)
with its records persisted in the Postgres ledger, so the 24-hour clean window is measurable
on the delivery workflow now; per-workflow clean windows, each project stating its own
limits, defaults and clean window in its own workflow definition, become generally
available when state tables are managed definitions, which is Phase D of this map.
Meta-harness `company/HARNESS-V3.md` §5 is not borrowed for this gate: it remains the
pilot-lane verdict, unchanged, measured side by side against the legacy system. (Amended
2026-12-04, owner decision recorded as meta-harness intent I109: as first written, this
gate borrowed §5's pilot measurement window — at least 14 days on the kernel, the last 7
with the full release path, at least 20 merged items.) The hand-back definition was
corrected the same day (intent I110), generalised from builds to items and their
recorded causes. Until
Phase C's instrumentation lands, the gate is judged from the ledger and the lifecycle events by
hand, and the judgement is recorded on the phase's first item. The ledger does not yet hold
everything the judgement needs: a no-change outcome carries its head commit but no failure
cause, and Kubernetes Job deadlines and lane-slot release times are not retained. A window is
verified only when, for every item that left work by escalation or with no change, its cause is
on record (an escalation cause, or a cause recorded for the no-change outcome), and when every
lane-slot hold can be compared with its Job's limit (the Job's deadline and the slot's release
time recorded). A window missing any of that evidence is unverified, not clean; recording it is
part of `sy-observability-export` in Phase C.

## Phase A — Identity and spec honesty (opens immediately)

Two independent chains; neither waits on the other.

**A1. Identity build-out** — SY-DEC-028's eight build entries, in their recorded order and with
their recorded dependencies: `sy-auth-adapter-boundary`, `sy-auth-token-adapter`,
`sy-principals-acting-identities`, `sy-credential-precedence`, `sy-two-party-audit`,
`sy-bootstrap-first-owner`, `sy-standing-start-authorization`, `sy-session-cutover`.

**What identity enables and constrains.** The concierge is an ordinary API client holding a
role, its every action attributable to an acting identity and audited like anyone else's;
this phase is what makes that true. Neither the concierge nor any tuning loop writes state
directly or mutates live configuration: state changes arrive only as workflow signals or API
requests, and tuning promotes only by adopting versioned definitions through the API (Phase E).

**A2. Spec honesty and the API contract** — `sy-spec-honesty`: `spec/openapi.json` (161 paths,
226 operations at adoption) is reconciled with `src/sortyard/api/permissions.py` (76 operations
at adoption): every declared operation is implemented or marked design-only in the spec, and a
contract test holds the declared and implemented counts together. `sy-api-idempotency-contract`:
every POST operation carries stated idempotency semantics in the spec, with the contract test
extended to refuse a POST without them. `sy-tracker-model-rule`: the relationship between kernel
items, backlog entries and Tasks is stated in one decision record and in DESIGN.md, so no API
client has to guess which model a write belongs to.

**Exit evidence:** all eight SY-DEC-028 items merged, with people authorizing through
second-factor-asserted sessions bound to principals and ordinary human operator tokens refused
on protected routes (SY-DEC-028 item 8's acceptance); the spec/implementation count check green
in CI with zero unmarked design-only operations; every POST in the spec carrying idempotency
semantics; the tracker-model record merged.

## Phase A′ — Definitions in the database (opens directly after Phase A, ahead of the platform gate; SY-DEC-040)

Owner intent I112 asked for this by name: the state table and the decision policy become
definitions a workspace or a project adopts, versioned in Postgres, not files in the image.
`sy-definitions-registry-store`: state tables and decision policies as immutable versions in
workspace and project scope, with the image's files as the default. `sy-definitions-registry-api`:
read, check and adopt through the API, with roles in the permission matrix.
`sy-definitions-pinning`: admission resolves the item's project's table and policy (project,
then workspace, then image) and the item keeps them for its life. `sy-console-definitions`: the
console screen that views and edits them. Then the rules still in `item.py` become table keys
(SY-DEC-040, amended 2026-12-06).

**Exit evidence:** an operator changes a project's state table in the console and saves; the
project's next item runs under it with no release; items already running are untouched; each
item's timeline names the definition scope and version it runs under.

## Phase B — Notifications and the durable outbox (gated: platform gate; depends: Phase A)

`sy-notify-outbox`: an outbox table written in the same transaction as the ledger event it
announces, with a delivery record per attempt (target, attempt count, last error, delivered
at). `sy-notify-design-35` (already in the kernel, escalated) decides the channel port
(`sortyard.notify_channels`), the built-in adapters and the answer path; its build entries are
the rest of this phase, in its recorded set: `sy-adapters-loader`, `sy-notify-dispatcher` (a
service outside the kernel reading the event stream through the API, the SY-DEC-014 pattern),
`sy-notify-addresses-api`, `sy-notify-answer-api`, `sy-notify-email`, `sy-notify-slack`,
`sy-notify-telegram`, `sy-notify-webpush`, `sy-console-notify-settings`. The alert lifecycle
from the spec (list, acknowledge, resolve) is implemented with the outbox, so an alert is a
record with a delivery trail, not a state a person has to poll. Intent I60's parity condition
applies before any switch-over from the legacy notifications API.

**Exit evidence:** an escalation on the dogfood lane produces an outbox row, a delivery by the
dispatcher through one adapter against its strict fake in CI and against the real channel in
the deployment, a recorded delivery, and a one-tap answer recorded as a two-party
`requestItemChange`; the alert list/acknowledge/resolve operations are in the runtime
permission matrix; a killed dispatcher loses no undelivered outbox rows (restart drains the
outbox).

## Phase C — Observability and cost accounting (gated: platform gate; runs alongside Phase B)

`sy-observability-export`: the API and kernel services export metrics and traces (request and
operation counts, state-transition counts, time-in-state histograms, dispatch and Job outcomes)
in the deployment's existing observability format. Cost accounting is SY-DEC-029's six build
entries, in their recorded order and with their recorded dependencies: `sy-usage-capture`,
`sy-usage-api`, `sy-budget-api`, `sy-budget-need`, `sy-usage-identity` (depends on
`sy-budget-need` and on Phase A's principals and two-party audit) and `sy-console-usage` —
usage recorded per stay, priced from a data file, spend readable per workspace, item and acting
identity, a spent budget pausing dispatch, and the console showing totals and budgets.

**Exit evidence:** the I105 bottleneck question is answerable from the export for the dogfood
lane (time per state, per stage, per check, with the slowest decile named); the HARNESS-V3 §5
win criteria are computable from exported metrics and the ledger without hand assembly; spend
per merged item on the dogfood lane is a number the API returns, with billed amounts and
list-price equivalents as separate totals (SY-DEC-029).

## Phase D — Versioned definition registry (gated: platform gate; depends: Phases A–C)

The state table and the decision policy are in the registry already (Phase A′, SY-DEC-040).
This phase takes the same three steps for the rest: roles, context recipes and archetypes
stored as versioned definitions in the same registry (`sortyard.workflow`), each version
immutable, each adoption an audited API write; readable and adoptable through the API with
roles in the permission matrix; lane capability files become registry definitions with their
current contents as version 1; every running item records the version of every definition it
runs under, and a definition change never alters in-flight behaviour.

**Exit evidence:** the shipped state table is served from the registry as a pinned version;
adopting a new policy version through the API changes the behaviour of newly admitted items
only; an item's timeline names the definition versions it ran under. This phase is the
meta-harness definitions-conformance work (the old Phase 5) pulled forward as a named
subsystem: meta-harness templates become archetype packs and prose rules become Policy objects
or minuted retirements, as registry content, after this phase lands.

## Phase E — Harness tuning, external (gated: platform gate; depends: Phase D; last)

`sy-eval-runner`: `services/eval_runner.py` gains its work loop — an eval is a versioned
definition, run against a candidate definition set, with results recorded as ledger events.
`sy-tuning-promotion`: the experiment-and-promotion pipeline outside the runtime — candidates
are proposed, probed by the eval runner, and promoted only as new definition versions adopted
through the API (intents I16, I48), each promotion reversible by re-adopting the prior version.
No component of this phase writes live configuration from inside the runtime.

**Exit evidence:** one tuning candidate (a context recipe or a policy) travels the full path —
proposed, evaluated against the recorded baseline, promoted as a new definition version,
measured on the dogfood lane, and rolled back by re-adoption — with every step in the ledger.

## Cut or deferred (SY-DEC-036 — named so they are not re-filed as gaps)

- A general cron or recurring-work scheduler in the product: **cut**. Temporal schedules and
  Kubernetes CronJobs cover recurrence.
- General dashboard authoring through the API: **deferred**. Saved views
  were taken out on 2026-12-31 (SY-DEC-023, amended); the already-filed `sy-console-views-write` item is
  superseded by SY-DEC-036 and is not part of this sequence.
- In-runtime self-tuning: **cut permanently** (Phase E is external by design).
- "A state machine for customer workflows at any level" as a claim: **narrowed** (SY-DEC-040,
  I112). User-configurable state machines and job graphs per workspace and project are in
  scope; the claim that Sortyard runs any process stays cut.
- Workflow authoring for arbitrary processes: **cut**; a definition holds no code and no
  expressions, and Temporal is rented, not rebuilt.

## Standing hardening (not a phase)

The kernel, scheduler, job runner and credential pool take hardening and throughput work, not
new features: intent I103 (test-suite pruning to the ~3-minute suite) and the I105 bottleneck
work, filed as ordinary items on the dogfood lane as the evidence names them. Legacy retirement
(the old Phase 4C: dispatcher absorption, `drive.py` and `plane_sync` retirement, Plane as an
optional projection) proceeds under intents I47/I62 on its own evidence, independent of the
phases above; the release-candidate and launch work (the old Phases 6A/6B) is re-sequenced
after Phase D, when the definitions it would publish are registry content.

---

## Provenance — the Phase 0–6 map this file carried until 2026-12-04

The corpus of groomed work by milestone, from the frontier design pass of 2026-11-07
(`CORPUS.md`), superseded as the forward plan by SY-DEC-036. Phase 0 (freeze the model),
Phase 1A (foundation), Phase 1B (shadow truth — the shadow conductor and release side were
removed by SY-DEC-027, 2026-12-03), Phase 2 (read-only glass over shadow data), Phase 3A (bound
execution core — mostly built: the kernel, admission, scheduler, job runner and credential pool
in the current tree are this phase's product; its eval runner was not built and is planned in
Phase E), Phase 3B (HARNESS authority cutover), Phase 4A (cutover
factory), Phase 4B (product cutovers: Rove, Loopmentum, Cortexplane), Phase 4C (legacy
retirement — proceeds independently, above), Phase 5 (definitions conformance — pulled forward
as Phase D above), Phase 6A (release candidate) and Phase 6B (launch — re-sequenced after
Phase D). The full text of the replaced map, including the items it named (for example SORTYARD-16,
which `docs/goldfish/phase-1-install-smoke.md` cites), is this file as of commit `bd43b6b`:
https://github.com/sortyard/sortyard/blob/bd43b6b/MILESTONES.md
