# Roadmap

As of 2026-12-11. The board is the task list of record: the Plane board **SORTYARD**
(<https://plane.ts.noncelogic.com/noncelogic/projects/10d493fb-4cef-4ef1-ab70-a0aefca87d59/issues/>,
workspace `noncelogic`). This page is the map; the board
holds the state of each entry. Regenerate the open-entry list with
[`where-we-are.sh`](where-we-are.sh).

## The vision in one paragraph

Sortyard should give the scale of many agent runs without losing what a local CLI session does
well: the agent sees the right instructions, skills and history; a person or agent can steer it
mid-flight; and what happened is plain to see. The platform is eighteen
[components](components/README.md), each owning a stable surface (API, versioned definitions,
events) and nothing more. Everything else (workflows, limits, models, layers, schedules,
budgets, environments) is tunable at any time, by a person or an agent, as a new traced version
in the definitions registry. A small set of invariants, the [runner doctrine](doctrine.md),
holds whatever is tuned.

The vision of record is meta-harness `projects/sortyard/PLATFORM-VISION.md` (owner intent I124,
2026-12-09). The evidence behind it is `ANALYSIS-2026-12-09-WHAT-SLOWS-US.md`: **context is the
main slowdown.** A lead's CLI session carries the org, project, job-class, phase and item
context in its head; a queue job starts with the checkout and a brief.

## How work is chosen

The registry rule (meta-harness `REGISTRY-REBUILD.md`, owner intent I125):

- Every entry carries a **runner** label. `runner:local-agent` means design, security,
  credential or evidence work (anything citing R1–R10), installs that touch RBAC, the chart or
  the worker, or work needing a person's account. It is built by a local agent under I120 and
  merged by PR. `runner:platform` means an ordinary, well-specified change the queue builds
  unattended.
- Every entry carries a **list** label: `list:shortlist` (unblocks the platform; do first, in
  order) or `list:later`.
- A `platform` entry is admitted only when its spec has named cases, an out-of-scope list, a
  user-flow acceptance test, a "Holds:" line where doctrine applies, and a feasibility note.
- Each "Later" design entry gets its own design and design review before any build.

## Done (merged)

What shipped in the push of 2026-12-09 to 12-10, with its install state. "Installed" means it
is in the Helm release on Pegasus; see [Where we are](where-we-are.md).

| Entry | What | PR | Installed |
|---|---|---|---|
| SORTYARD-277 `sy-spec-check-feasibility` | Admission refuses a spec relying on an operation or field that doesn't exist | sortyard#321 | yes (rev 178) |
| SORTYARD-279 `sy-brief-stop-when-done` | Build and fix briefs: done means the acceptance tests pass, then stop | sortyard#322 | yes |
| SORTYARD-281 `sy-recheck-needs-new-input` | A recheck with no new head goes to a decision | sortyard#323 | yes |
| SORTYARD-282 `sy-r4-pre-gate-jobs-collected` | Jobs the earlier kernel collected count as collected (R4) | sortyard#324 | yes (rev 167) |
| (part of SORTYARD-278) | Admission refuses a platform spec with no named cases or no out-of-scope entry | sortyard#325 | yes |
| SORTYARD-292 | The API's Role is get-only on the four legacy credential Secrets | sortyard#330 | yes |
| SORTYARD-295 | Per-repo onboarding checklist | sortyard#331 | yes (doc) |
| SORTYARD-315 | Red runs per command class; the fixer's whole-suite policy (analysis) | sortyard#336 | yes (doc) |
| SORTYARD-285 `sy-use-evidence-exec-window` | Close the kill window between agent start and the witness (R2, R10) | sortyard#338 | **no**: held on estate-gitops#340 |
| SORTYARD-317 `sy-bootstrap-first-owner` | First owner, `--on-behalf-of`, `break_glass`, `auth whoami` | sortyard#337 | **no**: held on estate-gitops#340 |
| SY-DEC-044 | The estate worker image is built for every worker-touching pin | sortyard c8cd61d4 | **no**: held on estate-gitops#340 |

Designs merged as design of record, build not started: SORTYARD-283 spec stage (#327),
SORTYARD-284 design workflow (#329), SORTYARD-303 layered persistence (#328), SORTYARD-294
environments per job class (#332), SORTYARD-299 non-code workflow (#333), SORTYARD-301 steering
in flight (#334), SORTYARD-302 concierge routine stops (#335). They live in
[`docs/decisions/`](../decisions/).

"Merged" is not "done" on the fix checklist: an item is ticked there only once it is merged,
installed **and** seen working on a real run. As of this date none of the shortlist fixes has
been seen on a real run.

## Next: the shortlist

In order, from the board (`list:shortlist`):

1. **SORTYARD-278** `sy-spec-check-consistency` (Todo): admission refuses a spec whose cases
   contradict its out-of-scope list. #325 shipped the "no named cases / no out-of-scope" half;
   the contradiction check is not built.
2. **SORTYARD-280** `sy-route-risky-to-local` (In Review): admission refuses a risky `platform`
   item with the reason `needs-local-agent`. PR sortyard#326 is open.

Then the install of what is merged (estate-gitops#340), which waits on an owner click (see
[Where we are](where-we-are.md)).

## Later, by component

The open `list:later` entries, grouped by the component they make real. Component numbers link
to the component pages.

| Component | Entries |
|---|---|
| [2 Orchestration](components/02-orchestration.md) | SORTYARD-290 `sy-operator-drain`; SORTYARD-293 `sy-install-as-merge`; SORTYARD-291 `sy-worker-from-kernel-release` |
| [3 Runtime harness](components/03-runtime-harness.md) | SORTYARD-336 `sy-harness-adapters`; SORTYARD-287 `sy-review-can-run-tests`; SORTYARD-288 `sy-review-refusal-outcome`; SORTYARD-289 `sy-builder-ci-parity` |
| [4 Synthetics](components/04-synthetics.md) | SORTYARD-330 `sy-observability-export`; SORTYARD-300 `sy-hand-actions-metric`; SORTYARD-314 `sy-lane-hour-rate` |
| [5 Workflow system](components/05-workflow-system.md) | SORTYARD-284 `sy-workflow-design`; SORTYARD-299 `sy-workflow-noncode` |
| [6 Layered persistence](components/06-layered-persistence.md) | SORTYARD-303 `sy-layered-persistence`; SORTYARD-304 `sy-item-layer-prior-attempts`; SORTYARD-305 `sy-project-agent-layer` |
| [7 Memory systems](components/07-memory-systems.md) | SORTYARD-306 `sy-brief-fidemra-lessons` |
| [8 RPC](components/08-rpc.md) | SORTYARD-301 `sy-rpc-steer-in-flight` |
| [9 API control plane](components/09-api-control-plane.md) | SORTYARD-334 `sy-job-definitions-triggers` (with 2, 5, 17, 18) |
| [10 Harness provider interface](components/10-harness-provider-interface.md) | SORTYARD-337 `sy-provider-kinds` |
| [11 User interface](components/11-user-interface.md) | SORTYARD-339 `sy-concierge`; SORTYARD-340 `sy-asks-inbox`; SORTYARD-302 `sy-concierge-routine-stops`; SORTYARD-338 `sy-user-views`; SORTYARD-313 `sy-console-usage`; SORTYARD-329 `sy-console-notify-settings` |
| [12 Planner](components/12-planner.md) | SORTYARD-283 `sy-spec-stage` |
| [13 Policy and identity](components/13-policy-and-identity.md) | SORTYARD-307 `sy-automation-principal`; SORTYARD-318 `sy-standing-start-authorization` (In Progress, PR #339 open); SORTYARD-319 `sy-session-cutover`; SORTYARD-312 `sy-usage-identity` |
| [14 Environment provisioning](components/14-environment-provisioning.md) | SORTYARD-294 `sy-environments-per-job-class`; SORTYARD-286 `sy-replica-credential-namespace` |
| [15 Budget and capacity](components/15-budget-and-capacity.md) | SORTYARD-308 `sy-budget-api`; SORTYARD-309 `sy-budget-need`; SORTYARD-310 `sy-usage-capture`; SORTYARD-311 `sy-usage-api` |
| [16 Evals and tuning](components/16-evals-and-tuning.md) | SORTYARD-331 `sy-eval-runner`; SORTYARD-332 `sy-tuning-promotion`; SORTYARD-316 `sy-baseline-actions-compare` |
| [17 Connectors and events](components/17-connectors-and-events.md) | SORTYARD-335 `sy-connector-registry`; SORTYARD-320 to 328 (notification outbox, adapter loader, dispatcher, addresses, answers, email, Slack, Telegram, Web Push) |
| [18 Definitions registry](components/18-definitions-registry.md) | SORTYARD-334 `sy-job-definitions-triggers` |
| Lanes | SORTYARD-296 `sy-trial-walwarden`; SORTYARD-297 `sy-trial-rove`; SORTYARD-298 `sy-trial-fidemra-spec` |

## The 2026-12-11 roadmap additions

Owner direction of 2026-12-11 (meta-harness
`ROADMAP-2026-12-11-TRIGGERS-CONNECTORS-CONCIERGE.md`) adds seven `local-agent` `later` entries,
SORTYARD-334 to 340. None is admitted, and none jumps the shortlist. Their order:

1. **Job definitions and triggers** (SORTYARD-334) with the **connector registry**
   (SORTYARD-335), designed together, since connectors feed triggers. One path to running
   anything: a *job definition* (a workflow, a job class, an input schema, limits) is started
   by a *trigger* (a schedule, an external or internal event, or a person through the API),
   which produces a deduplicated, audited *run request* admitted against policy and budget.
   Temporal schedules and signals carry the mechanics.
2. **Harness adapters** (SORTYARD-336), then **provider kinds** (SORTYARD-337): any harness
   plugs in through one contract that carries the doctrine; providers are subscriptions, API
   keys or gateway endpoints, with a harness compatibility map.
3. **The asks inbox** (SORTYARD-340), **user views** (SORTYARD-338), then **the concierge**
   (SORTYARD-339). The inbox builds on today's asks and can start any time: typed asks
   (choice, blocker, document review, prototype review, guided change review, approval), each
   pinned to the version of its material; answers drafted, then sent as one audited
   `requestItemChange`. The thread shows *delivered* when the workflow accepts the signal and
   *picked up* when the item's next Job starts with the answer. An agent may also post an ask
   without stopping; its answer is supplied only as input to the item's next Job, never into
   the running agent. Views become versioned definitions
   people fork; one concierge on every console screen and in chat channels, acting only
   through the API under its own principal.

## Where today's problems land

From the vision, so a newcomer can see why the order is what it is.

| Problem | Components |
|---|---|
| Asks don't become good specs | 12 Planner, 5 Workflow |
| No design phase for risky items | 5 Workflow |
| Jobs start cold (context) | 6 Layered persistence, 7 Memory |
| Lanes starve for ready work | 12 Planner |
| Stalls cost hours and need a person | 8 RPC, 11 Concierge |
| The system can't ship changes to itself | 18 Registry, 14 Environments, 2 Orchestration |
| Pipeline edge cases surface one at a time | 4 Synthetics, each fix in its owning component |
| Usage limits hit without warning | 15 Budget and capacity |
| Every repo needs groundwork | the project agent layer (6), 14 Environments |
