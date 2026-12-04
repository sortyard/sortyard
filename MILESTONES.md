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
phase after Phase A opens only when the Sortyard dogfood lane beats the legacy-platform
baseline under the win criteria in meta-harness `company/HARNESS-V3.md` §5, measured the same
way, side by side: at least 14 days on the kernel, the last 7 with the full release path, and
at least 20 merged items. Criteria 1–6 (no ownerless or unlimited states; no item waiting over
24 hours without a recorded decision; zero operator actions by hand in the final 7 days; zero
builds ending with no change for an environment or access reason; merge-to-live p50 no worse
than legacy with p95 under 2 hours and a live mark on every merged item; no green proof while
production is not serving) are where the win has to be. Criteria 7–9 (reviews per PR, fix-round
share, lead time, merges per lane-day, automatic rollbacks) are do-no-harm. Criterion 10
(hand-written kernel under 5,000 lines) is the guard against building the same thing again.
Phase C's instrumentation is what produces these numbers; until it lands, the gate is judged
from the ledger and the lifecycle events by hand, and the judgement is recorded on the phase's
first item.

## Phase A — Identity and spec honesty (opens immediately)

Two independent chains; neither waits on the other.

**A1. Identity build-out** — SY-DEC-028's eight build entries, in their recorded order and with
their recorded dependencies: `sy-auth-adapter-boundary`, `sy-auth-token-adapter`,
`sy-principals-acting-identities`, `sy-credential-precedence`, `sy-two-party-audit`,
`sy-bootstrap-first-owner`, `sy-standing-start-authorization`, `sy-session-cutover`.

**A2. Spec honesty and the API contract** — `sy-spec-honesty`: `spec/openapi.json` (161 paths,
226 operations at adoption) is reconciled with `src/sortyard/api/permissions.py` (43 operations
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
in the deployment's existing observability format. Cost accounting is SY-DEC-029's build
entries: `sy-usage-capture`, `sy-usage-identity` (depends on Phase A's principals and
two-party audit), `sy-usage-api`, `sy-budget-api`, `sy-budget-need` — usage recorded per stay,
priced from a data file, spend readable per workspace, item and acting identity, a spent budget
pausing dispatch.

**Exit evidence:** the I105 bottleneck question is answerable from the export for the dogfood
lane (time per state, per stage, per check, with the slowest decile named); the HARNESS-V3 §5
win criteria are computable from exported metrics and the ledger without hand assembly; spend
per merged item on the dogfood lane is a number the API returns.

## Phase D — Versioned definition registry (gated: platform gate; depends: Phases A–C)

`sy-definitions-registry-store`: workflows, roles, policies, context recipes and archetypes
stored as versioned definitions in Postgres, each version immutable, each adoption an audited
API write. `sy-definitions-registry-api`: the definitions are readable and adoptable through
the API with roles in the permission matrix; the state table and lane capability files become
registry definitions with their current contents as version 1. `sy-definitions-pinning`: every
running item records the version of every definition it runs under, and a definition change
never alters in-flight behaviour (the state table already behaves this way; this item makes it
universal and tested).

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
- General dashboard authoring through the API: **deferred**. Saved views stay A2UI v1.0
  read-bound surfaces (SY-DEC-023); the already-filed `sy-console-views-write` item is
  superseded by SY-DEC-036 and is not part of this sequence.
- In-runtime self-tuning: **cut permanently** (Phase E is external by design).
- "A state machine for customer workflows at any level" as a claim: **cut**. Generalization
  waits for Phase D and a second workflow family that actually exists.
- Workflow authoring for arbitrary processes: **cut**; Temporal is rented, not rebuilt.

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
execution core — built: the kernel, admission, scheduler, job runner and credential pool in the
current tree are this phase's product), Phase 3B (HARNESS authority cutover), Phase 4A (cutover
factory), Phase 4B (product cutovers: Rove, Loopmentum, Cortexplane), Phase 4C (legacy
retirement — proceeds independently, above), Phase 5 (definitions conformance — pulled forward
as Phase D above), Phase 6A (release candidate) and Phase 6B (launch — re-sequenced after
Phase D). The full text of the replaced map is in this file's git history at the SY-DEC-036
adoption commit.
