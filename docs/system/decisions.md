# Decisions index

The history of why Sortyard is as it is. Decisions are not documentation of the current system:
the [component pages](components/README.md) are. Read a decision when you need to know why, or
before you change something a decision settled.

There are two places:

- **[`DECISIONS.md`](../../DECISIONS.md)** at the repo root: the log of SY-DEC records, oldest
  first (about 7,200 lines). Records are amended in place with dated amendments; a later record
  can narrow an earlier one.
- **[`docs/decisions/`](../decisions/)**: longer design notes. Some are decisions of record;
  most of the December ones are **designs of record for review, not built**.

"Component" below uses the numbers of the [component pages](components/README.md); "ops" is
[Operations](operations.md) and "lanes" is estate lane history. "In force" means the record
describes current behaviour as far as these pages checked; it is not a line-by-line audit.

## Design notes in docs/decisions/

| Note | Board | Component | State |
|---|---|---|---|
| [`workflow-engine.md`](../decisions/workflow-engine.md) (SY-DEC-007) | — | 2 | Decided, built: Temporal behind `src/sortyard/engine/` |
| [`appwrite-substrate.md`](../decisions/appwrite-substrate.md) (SY-DEC-004) | — | — | No longer applies to the core (SY-DEC-005 amendment) |
| [`spec-stage.md`](../decisions/spec-stage.md) | SORTYARD-283 | 12 | Design of record, not built |
| [`design-workflow.md`](../decisions/design-workflow.md) | SORTYARD-284 | 5 | Design of record, not built |
| [`layered-persistence.md`](../decisions/layered-persistence.md) | SORTYARD-303 | 6, 7 | Design of record, not built |
| [`environments-per-job-class.md`](../decisions/environments-per-job-class.md) | SORTYARD-294 | 14 | Design of record, not built |
| [`workflow-noncode-settled.md`](../decisions/workflow-noncode-settled.md) | SORTYARD-299 | 5 | Design of record, not built (supersedes [`workflow-noncode.md`](../decisions/workflow-noncode.md)) |
| [`steering-in-flight.md`](../decisions/steering-in-flight.md) | SORTYARD-301 | 8 | Design of record, not built |
| [`concierge-routine-stops.md`](../decisions/concierge-routine-stops.md) | SORTYARD-302 | 11, 8 | Design of record, not built |
| [`red-run-policy.md`](../decisions/red-run-policy.md) | SORTYARD-315 | 4, 16 | Analysis of record; changes no code |

## By component

| Component | Decisions |
|---|---|
| Whole system | SY-DEC-001 (stack), SY-DEC-005 (kernel scope), SY-DEC-036 (deterministic substrate, one API, concierge and tuning outside) |
| [1 Job runner](components/01-job-runner.md) | SY-DEC-012, SY-DEC-028 (4).1, SY-DEC-031, SY-DEC-037, SY-DEC-040, SY-DEC-044 |
| [2 Orchestration](components/02-orchestration.md) | SY-DEC-007, SY-DEC-009, SY-DEC-010, SY-DEC-016, SY-DEC-019, SY-DEC-026, SY-DEC-040, SY-DEC-048 |
| [3 Runtime harness](components/03-runtime-harness.md) | SY-DEC-012, SY-DEC-034, SY-DEC-037, SY-DEC-043 |
| [4 Synthetics](components/04-synthetics.md) | SY-DEC-014, SY-DEC-018, SY-DEC-020, SY-DEC-032; `red-run-policy.md` |
| [5 Workflow system](components/05-workflow-system.md) | SY-DEC-009, SY-DEC-015, SY-DEC-016, SY-DEC-019, SY-DEC-024, SY-DEC-034, SY-DEC-040, SY-DEC-041, SY-DEC-043; `design-workflow.md`, `workflow-noncode.md` |
| [6 Layered persistence](components/06-layered-persistence.md) | SY-DEC-034; `layered-persistence.md` |
| [7 Memory systems](components/07-memory-systems.md) | SY-DEC-036; `layered-persistence.md` |
| [8 RPC](components/08-rpc.md) | SY-DEC-015, SY-DEC-042, SY-DEC-043; `steering-in-flight.md`, `concierge-routine-stops.md` |
| [9 API control plane](components/09-api-control-plane.md) | SY-DEC-021, SY-DEC-028, SY-DEC-035, SY-DEC-036 |
| [10 Harness provider interface](components/10-harness-provider-interface.md) | SY-DEC-028 (3), SY-DEC-031, SY-DEC-033 |
| [11 User interface](components/11-user-interface.md) | SY-DEC-023, SY-DEC-030, SY-DEC-036, SY-DEC-042; `concierge-routine-stops.md` |
| [12 Planner](components/12-planner.md) | SY-DEC-021, SY-DEC-039, SY-DEC-040 (I116, I117); `spec-stage.md` |
| [13 Policy and identity](components/13-policy-and-identity.md) | SY-DEC-028, SY-DEC-035 |
| [14 Environment provisioning](components/14-environment-provisioning.md) | SY-DEC-030, SY-DEC-044; `environments-per-job-class.md` |
| [15 Budget and capacity](components/15-budget-and-capacity.md) | SY-DEC-017, SY-DEC-029, SY-DEC-031 |
| [16 Evals and tuning](components/16-evals-and-tuning.md) | SY-DEC-029, SY-DEC-036 |
| [17 Connectors and events](components/17-connectors-and-events.md) | SY-DEC-008, SY-DEC-014, SY-DEC-022, SY-DEC-042 |
| [18 Definitions registry](components/18-definitions-registry.md) | SY-DEC-040, SY-DEC-043 |
| [Operations](operations.md) | SY-DEC-038 (onboarding), SY-DEC-044 (estate worker image) |
| Lane history | SY-DEC-011, SY-DEC-013 (the Walwarden lane move) |

## Every SY-DEC record

| Record | Date | Title | Component | State |
|---|---|---|---|---|
| [SY-DEC-001](../../DECISIONS.md#sy-dec-001--tech-stack-2026-11-07-decided-by-joe) | 2026-11-07 | Tech stack | all | In force |
| [SY-DEC-004](../../DECISIONS.md#sy-dec-004--appwrite-substrate-2026-11-15) | 2026-11-15 | Appwrite substrate | — | No longer applies to the core |
| [SY-DEC-005](../../DECISIONS.md#sy-dec-005--composed-ecosystem-control-plane-2026-11-15-amended-to-the-kernel-scope-2026-11-23) | 2026-11-15 | Composed ecosystem control plane | all | In force |
| [SY-DEC-006](../../DECISIONS.md#sy-dec-006--first-class-operating-processes-2026-11-16) | 2026-11-16 | First-class operating processes | — | Requirement-era; not built |
| [SY-DEC-007](../../DECISIONS.md#sy-dec-007--durable-workflow-engine-2026-11-23) | 2026-11-23 | Durable workflow engine | 2 | In force |
| [SY-DEC-008](../../DECISIONS.md#sy-dec-008--signing-the-github-app-token-cryptography-2026-11-23) | 2026-11-23 | Signing the GitHub App token: `cryptography` | 17 | In force |
| [SY-DEC-009](../../DECISIONS.md#sy-dec-009--a-merge-that-never-happens-is-decided-not-re-armed-for-ever-2026-11-24) | 2026-11-24 | A merge that never happens is decided, not re-armed for ever | 5 | In force |
| [SY-DEC-010](../../DECISIONS.md#sy-dec-010--what-the-kernel-is-and-what-it-may-import-2026-11-24) | 2026-11-24 | What the kernel is and what it may import | 2, 17 | In force, amended by SY-DEC-048 |
| [SY-DEC-011](../../DECISIONS.md#sy-dec-011--what-the-walwarden-lane-move-accepts-and-what-guards-a-walwarden-merge-2026-11-24) | 2026-11-24 | What the Walwarden lane move accepts, and what guards a walwarden merge | lanes | In force |
| [SY-DEC-012](../../DECISIONS.md#sy-dec-012--the-agent-ended-sentinel-and-the-review-answer-are-sealed-with-a-per-job-key-2026-11-24) | 2026-11-24 | The agent-ended sentinel and the review answer are sealed with a per-Job key | 1, 3 | In force |
| [SY-DEC-013](../../DECISIONS.md#sy-dec-013--who-owns-the-walwarden-boards-alert-and-decision-items-after-the-lane-move-2026-11-24) | 2026-11-24 | Who owns the Walwarden board's alert and decision items after the lane move | lanes | In force |
| [SY-DEC-014](../../DECISIONS.md#sy-dec-014--the-red-main-observer-sits-outside-the-kernel-and-talks-to-it-through-the-api-2026-11-24) | 2026-11-24 | The red-main observer sits outside the kernel and talks to it through the API | 4, 17 | In force |
| [SY-DEC-015](../../DECISIONS.md#sy-dec-015--the-table-answers-a-question-once-churn-and-repeats-go-to-a-person-2026-11-28) | 2026-11-28 | The table answers a question once; churn and repeats go to a person | 5, 8 | In force |
| [SY-DEC-016](../../DECISIONS.md#sy-dec-016--a-review-that-is-never-given-is-decided-not-redispatched-for-ever-2026-11-28) | 2026-11-28 | A review that is never given is decided, not redispatched for ever | 2, 5 | In force |
| [SY-DEC-017](../../DECISIONS.md#sy-dec-017--a-model-account-out-of-capacity-parks-the-item-until-the-reset-2026-11-28) | 2026-11-28 | A model account out of capacity parks the item until the reset | 15 | In force |
| [SY-DEC-018](../../DECISIONS.md#sy-dec-018--the-walwarden-release-workflow-canaries-on-container-apps-revisions-2026-11-28) | 2026-11-28 | The Walwarden release workflow canaries on Container Apps revisions | 4 (Walwarden) | In force |
| [SY-DEC-019](../../DECISIONS.md#sy-dec-019--an-escalated-item-gives-its-slot-back-and-ends-at-its-limit-2026-11-28) | 2026-11-28 | An escalated item gives its slot back and ends at its limit | 2, 5 | In force |
| [SY-DEC-020](../../DECISIONS.md#sy-dec-020--the-release-queue-newest-merge-wins-the-canary-stage-is-dispatched-2026-11-28) | 2026-11-28 | The release queue: newest merge wins, the canary stage is dispatched | 4 (Walwarden) | In force |
| [SY-DEC-021](../../DECISIONS.md#sy-dec-021--the-backlog-is-its-own-record-ranked-until-admission-2026-11-30) | 2026-11-30 | The backlog is its own record, ranked until admission | 12 | In force |
| [SY-DEC-022](../../DECISIONS.md#sy-dec-022--a-repositorys-github-calls-are-made-as-the-app-that-names-it-2026-12-01) | 2026-12-01 | A repository's GitHub calls are made as the App that names it | 17 | In force |
| [SY-DEC-023](../../DECISIONS.md#sy-dec-023--the-console-renders-a2ui-views-with-shadcnui-components-2026-12-01) | 2026-12-01 | The console renders A2UI views with shadcn/ui components | 11 | In force |
| [SY-DEC-024](../../DECISIONS.md#sy-dec-024--one-full-review-per-item-every-later-review-verifies-2026-12-03) | 2026-12-03 | One full review per item; every later review verifies | 5 | In force |
| [SY-DEC-026](../../DECISIONS.md#sy-dec-026--withdrawn-by-sy-dec-048-2026-12-03) | 2026-12-03 | Withdrawn by SY-DEC-048 | 2 | Withdrawn |
| [SY-DEC-027](../../DECISIONS.md#sy-dec-027--the-shadow-conductor-and-the-release-side-are-removed-2026-12-03) | 2026-12-03 | The shadow conductor and the release side are removed | — | Removal done |
| [SY-DEC-028](../../DECISIONS.md#sy-dec-028--sortyard-is-multi-player-extensible-authentication-principals-and-acting-identities-shared-and-personal-credentials-two-party-audit-2026-12-03) | 2026-12-03 | Sortyard is multi-player: extensible authentication, principals and acting identities, shared and personal credentials, two-party audit | 13, 10, 9 | Partly built (entries 7 and 8 not built) |
| [SY-DEC-029](../../DECISIONS.md#sy-dec-029--usage-is-recorded-per-stay-in-the-outcome-priced-from-a-data-file-a-spent-budget-pauses-dispatch-2026-12-03) | 2026-12-03 | Usage is recorded per stay in the outcome, priced from a data file; a spent budget pauses dispatch | 15, 16 | Decided, not built |
| [SY-DEC-030](../../DECISIONS.md#sy-dec-030--the-console-bundle-is-a-build-output-built-in-the-image-and-in-ci-2026-12-03) | 2026-12-03 | The console bundle is a build output, built in the image and in CI | 11 | In force |
| [SY-DEC-031](../../DECISIONS.md#sy-dec-031--jobs-run-on-the-stored-credentials-and-capacity-is-per-credential-2026-12-03) | 2026-12-03 | Jobs run on the stored credentials, and capacity is per credential | 10, 15 | In force |
| [SY-DEC-032](../../DECISIONS.md#sy-dec-032--a-products-errors-one-error-source-port-items-for-new-and-risen-groups-after-promote-an-error-rate-check-in-the-release-contract-2026-12-03) | 2026-12-03 | A product's errors: one error-source port, items for new and risen groups after promote, an error-rate check in the release contract | 4 | Decided, not built |
| [SY-DEC-033](../../DECISIONS.md#sy-dec-033--a-workspace-wide-operator-signs-subscriptions-in-and-removes-them-2026-12-03) | 2026-12-03 | A workspace-wide operator signs subscriptions in and removes them | 10 | In force |
| [SY-DEC-034](../../DECISIONS.md#sy-dec-034--fix-rounds-stop-on-evidence-not-round-caps-history-in-the-brief-the-fixers-stuck-time-limits-2026-12-03) | 2026-12-03 | Fix rounds stop on evidence, not round caps: history in the brief, the fixer's stuck, time limits | 5, 3, 6 | In force |
| [SY-DEC-035](../../DECISIONS.md#sy-dec-035--a-renewal-does-not-revoke-the-token-it-renews-2026-12-04) | 2026-12-04 | A renewal does not revoke the token it renews | 13 | In force |
| [SY-DEC-036](../../DECISIONS.md#sy-dec-036--sortyard-is-a-deterministic-work-execution-substrate-deterministic-subsystems-one-api-the-concierge-and-tuning-outside-the-runtime-2026-12-04) | 2026-12-04 | Sortyard is a deterministic work-execution substrate: deterministic subsystems, one API, the concierge and tuning outside the runtime | all, 16, 11 | In force (direction) |
| [SY-DEC-037](../../DECISIONS.md#sy-dec-037--a-build-stopped-at-its-limit-keeps-its-work-pushed-and-the-next-build-continues-it-2026-12-06) | 2026-12-06 | A build stopped at its limit keeps its work: pushed, and the next build continues it | 1, 3 | In force |
| [SY-DEC-038](../../DECISIONS.md#sy-dec-038--onboarding-install-connect-a-repository-one-starter-item-to-a-merge-2026-12-06) | 2026-12-06 | Onboarding: install, connect a repository, one starter item to a merge | ops | In force |
| [SY-DEC-039](../../DECISIONS.md#sy-dec-039--items-backlog-entries-and-tasks-one-model-per-write-2026-12-06) | 2026-12-06 | Items, backlog entries and Tasks: one model per write | 12 | In force |
| [SY-DEC-040](../../DECISIONS.md#sy-dec-040--the-job-is-the-primitive-event-driven-lifecycle-state-machines-and-job-graphs-as-adopted-definitions-2026-12-06) | 2026-12-06 | The job is the primitive: event-driven lifecycle, state machines and job graphs as adopted definitions | 18, 5, 2 | Partly built |
| [SY-DEC-041](../../DECISIONS.md#sy-dec-041--a-verify-round-blocks-only-on-what-the-commits-since-the-last-review-introduced-2026-12-06) | 2026-12-06 | A verify round blocks only on what the commits since the last review introduced | 5 | In force |
| [SY-DEC-042](../../DECISIONS.md#sy-dec-042--notifications-a-channel-port-outside-the-kernel-one-tap-answers-that-move-work-forward-or-hold-it-the-console-for-anything-destructive-2026-12-06) | 2026-12-06 | Notifications: a channel port outside the kernel, one-tap answers that move work forward or hold it, the console for anything destructive | 17, 8 | Decided, not built |
| [SY-DEC-043](../../DECISIONS.md#sy-dec-043--the-one-pass-workflow-local-proof-one-review-one-fix-round-that-answers-every-finding-2026-12-07) | 2026-12-07 | The one-pass workflow: local proof, one review, one fix round that answers every finding | 5 | In force, amended by SY-DEC-049 |
| [SY-DEC-044](../../DECISIONS.md#sy-dec-044--the-estate-worker-image-ghcriononcelogicwalwarden-worker-is-built-for-every-worker-touching-pin-by-a-workflow-the-follower-dispatches-2026-12-10-the-original-sy-dec-032-number-collided-with-the-product-errors-record-on-main) | 2026-12-10 | The estate worker image (ghcr.io/noncelogic/walwarden-worker) is built for every worker-touching pin, by a workflow the follower dispatches | 14, ops | Built; held on package visibility |
| [SY-DEC-048](../../DECISIONS.md#sy-dec-048--the-kernel-is-its-import-boundary-2026-12-20) | 2026-12-20 | The kernel is its import boundary | 2, 17 | In force |
| [SY-DEC-049](../../DECISIONS.md#sy-dec-049--an-attempt-ends-on-evidence-starts-over-smaller-and-then-makes-room-2026-12-30) | 2026-12-30 | An attempt ends on evidence, starts over smaller, and then makes room | 5 | In force |

SY-DEC-002, -003 and -025 do not appear in the log. SY-DEC-044 was first numbered SY-DEC-032,
which collided with the product-errors record.

## Known drift between decisions and code

Found while writing this set (2026-12-11). Each is a decision text that no longer matches the
code; the code is described on the component pages.

- **SY-DEC-031** says Jobs read `sortyard-credential-<kind>` by reference and never copy it.
  Under R3 each Job gets its own immutable copy of the chosen value.
- **SY-DEC-029** (usage priced per stay, a spent budget pauses dispatch) and **SY-DEC-042**
  (notifications) read as current behaviour in places; neither is built.
- **The runner doctrine's R10 "Current"** (meta-harness) lists the read-only root filesystem,
  `runAsNonRoot` and the memory-backed key as not held; they are held since #289. The same
  stale line is in `environments-per-job-class.md`.
