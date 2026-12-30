# An item's life, end to end

One item, from someone's ask to a merge running on Pegasus, naming at each step the
[component](components/README.md) that acts, the state it is in, and the code. Words are used as
defined in [Concepts](concepts.md). Checked against `c8cd61d4`; code paths are under
`src/sortyard/` unless shown otherwise.

```
ask ─▶ spec ─▶ admission ─▶ planning ─▶ admitted ─▶ building ─▶ checking ──green──▶ reviewing ──approved──▶ merging ─▶ merged
                                                                 │    ▲                 │                     ▲
                                                             red │    │ fixed           │ findings            │ green
                                                                 ▼    │                 ▼                     │
                                                            fixing-checks             fixing ──fixed──▶ checking-after-fix
                                                                                        ▲                     │
                                                                                        └─────────red─────────┘
any stop ─▶ decision ─▶ answered by the policy, or escalated ─▶ person answer
merged ─▶ follower pin PR ─▶ one review ─▶ merge ─▶ helm upgrade on Pegasus ─▶ smoke checks
```

## 1. Ask → spec (by hand)

**Component:** [12 Planner](components/12-planner.md), not built. A lead or a builder writes the
spec by hand: `outcome`, `acceptance` tests, and for a `runner: platform` spec named `cases` and
an `OUT OF SCOPE` entry, plus a `feasibility` list of the operations and fields it relies on.
The spec stage that would do this is a design only
([`docs/decisions/spec-stage.md`](../decisions/spec-stage.md), SORTYARD-283).

Optionally the spec is first filed as a **backlog entry** (`createBacklogEntry`,
`sortyard-backlog add`) and ranked there until someone admits it
([`admit_backlog_entry`](../../src/sortyard/api/handlers.py#L4224)).

## 2. Admission

**Component:** [9 API](components/09-api-control-plane.md) and [12 Planner](components/12-planner.md)
(the gate). **Code:** `admitItem` → [`admit_item`](../../src/sortyard/api/handlers.py#L3618) →
[`admit`](../../src/sortyard/api/handlers.py#L3793) → [`admission.check`](../../src/sortyard/kernel/admission.py#L315).

Admission collects every reason a spec fails and refuses with HTTP 422 `{"reasons": [...]}`:
no outcome or acceptance test; a `feasibility` reference to an operation or schema field that
does not exist (#321); for a platform spec, no named cases or no out-of-scope entry (#325); an
unknown project, lane, base or risk tier; an undeclared need; a `blocked_by` that does not
resolve. The same id with different content gets 409.

If the spec passes, the admission transaction writes the item, its spec and its links and
audits `create item` with both parties. The **item pin** (the current state table and decision
policy, resolved by [`pin_for`](../../src/sortyard/api/handlers.py#L3666)) is committed first
on a connection of its own ([`keep_pin`](../../src/sortyard/api/handlers.py#L3746)), so that if
the engine takes the start but the answer is lost, a retry pins the same versions. Then, still
inside the admission transaction, the item's engine workflow is started
([`start_item`](../../src/sortyard/kernel/item.py#L170)); an engine that refuses the start
leaves no item behind. The workflow id is derived from workspace and item
([`workflow_id`](../../src/sortyard/kernel/item.py#L108)); the engine refuses a second start.

## 3. Planning

**State:** `planning` (holds no slot). **Component:** [2 Orchestration](components/02-orchestration.md).
**Owner:** `dependency-planner`, [`Planner.plan`](../../src/sortyard/kernel/preflight.py#L525).

The planner probes each need the lane declares, with a probe Job if needed. Outcomes: `ready`
→ `admitted`; a missing need → `waiting` (gives back the slot, comes back to planning when the
need is met); an undeclared need → `decision` (`unknown-need`).

## 4. The queue

**State:** `admitted`. **Owner:** `scheduler`, [`Scheduler`](../../src/sortyard/kernel/scheduler.py#L152).

An item gets a lane slot when every item it is blocked by has merged and the lane has a free
slot. Among ready items, the one the most others wait on goes first, then admission order.
The grant is a row in `item_slot`, written under a lane lock. The ledger records `released`.

## 5. Build

**State:** `building`. **Owners:** `executor` — [`Launcher.launch`](../../src/sortyard/lane/worker.py#L1829) and
[`Launcher.observe`](../../src/sortyard/lane/worker.py#L2096). **Components:** [1 Job runner](components/01-job-runner.md),
[3 Runtime harness](components/03-runtime-harness.md), [10 Providers](components/10-harness-provider-interface.md).

1. The kernel resolves the stage's model credential; when one is chosen (always, on a lane
   whose credentials are stored, as on Pegasus) it is the only one the agent gets
   ([R1](doctrine.md#r1-one-credential-one-place)). It builds the brief ([`brief`](../../src/sortyard/lane/worker.py#L864)) and the Job manifest
   ([`manifest`](../../src/sortyard/lane/worker.py#L1095)), and creates the Job, its brief ConfigMap, its token
   Secret and its own copy of the credential.
2. `clone` checks out the item's branch (continuing earlier pushed work, SY-DEC-037) or the
   base; `agent` runs the agent command with the brief on standard input and its deadline
   ([R6](doctrine.md#r6-real-time)); the `witness` seals the credential-use record just before
   the agent starts ([R2](doctrine.md#r2-use-is-evidence-not-inference)); `push` pushes
   `sy/<item>@a<admission>` (the admission's own branch, or the one the item last pushed to) from a clean clone and reports one result.
3. The pull request is opened by the lane adapter ([`lane/github.py`](../../src/sortyard/lane/github.py) via
   [`ensure_pull`](../../src/sortyard/lane/runtime.py#L166)).
4. The kernel reads the results, audits the push and the use, collects the log, and only then
   deletes the Job ([R4](doctrine.md#r4-collect-before-delete)).

A credential out of quota fails over to another (`-f1`); if none is left the item waits until
the reset ([15 Budget and capacity](components/15-budget-and-capacity.md)). A build stopped at
its limit still pushes its commits and the next build continues them
([R5](doctrine.md#r5-work-is-never-discarded)).

## 6. CI

**State:** `checking`. **Owner:** `ci-adapter`, [`CiAdapter`](../../src/sortyard/lane/github.py#L730).
**Component:** [17 Connectors](components/17-connectors-and-events.md).

The observer polls the pull request's checks. Green → `reviewing`. Red → `fixing-checks`
(with the failed checks' output read for the fix brief); a fixed `fixing-checks` goes back to
`checking`, so the first review sees green CI. Red because the base is red →
`waiting-on-base`. GitHub Actions itself down → `waiting-on-ci`.

## 7. Review

**State:** `reviewing`. **Owner:** `reviewer` (the same launcher, review mode; on Pegasus the
estate agent runs Codex). The review answers approved → `merging`, or findings → `fixing`. A later review of the same
item reviews only the diff since the last one: after a fix round, whether fewer blocking findings
are open (else the attempt is over and the item starts over, [SY-DEC-049](../../DECISIONS.md);
[`fix_diff_bounded`](../../src/sortyard/lane/worker.py#L1283)); commits
after an approval get an ordinary verdict, which may raise new findings.
The review's whole result is recovered from the termination message or the kept log, or the
item goes to a person ([R9](doctrine.md#r9-no-finding-is-dropped)). Each finding may name the
doctrine rule it breaks.

## 8. Fix rounds

**States:** `fixing` (review findings), then `checking-after-fix`; or `fixing-checks` (red CI
before the first review), then `checking`. **Owners:** `executor` for the fix stays,
`ci-adapter` for the checking stays.

The fix brief carries the findings as data ([R8](doctrine.md#r8-findings-are-data)), the
failed check output, and the history of earlier rounds (up to 20 entries; SY-DEC-034), and says
to stop when the acceptance tests pass (#322). The fixer answers each finding; it may answer
`stuck`. Fixed → `checking-after-fix` → green → `merging`; red → `fixing` again.

Rounds are not counted (SY-DEC-034). They stop on evidence, by separate paths:

- a fix that changes nothing answers `no-change` → decision, which offers `recheck` (the head's
  checks read again: green → `reviewing`). A fix sent for failed checks (not for a merge
  conflict or a review's findings) whose head's required checks have all passed since it was
  sent (a re-run went green) is `checks-green` instead, no decision: from `fixing-checks` or
  `fixing` → `reviewing` with that head, carrying the green record (pull request, head, passed
  checks) a person-owned merge is matched against (sy-no-change-green-to-review; the
  executor's look reads the checks through the CI adapter, read only);
- the fixer's `stuck` or an `unrelated-failure` → decision; an `unresolved` finding goes on to the
  checks, and the review after them says what is open;
- a recheck with no new head that fails again → decision with cause `no-progress`, not another
  fix round (#323; [`item_workflow`](../../src/sortyard/kernel/item.py#L1130));
- the stay's limit → decision.

The table format also has a general repeat-head guard (a state's `progress` entry: the same work
on the same head is `no-progress`), but the shipped version 9 table sets it on no state, so it
is not active today.

## 9. Stops, decisions and person answers

**States:** `decision`, `escalated`. **Components:** [5 Workflow](components/05-workflow-system.md),
[8 RPC](components/08-rpc.md), [13 Policy](components/13-policy-and-identity.md).

When the table needs a choice, the item goes to `decision` with a cause. The pinned decision
policy answers by rule if it can, else the item's own default, else the table's. A question the
table already answered once, or a cause listed as `not-by-table`, may not fall back to the
table's answer and escalates; a cause listed as `always-person` (`no-progress`,
`output-unavailable`) goes to a person even when the policy has an answer. `escalated` gives back the slot, shows
in `listProjectAsks`, and withdraws by default after 24 hours.

A person answers with `requestItemChange`
([`request_item_change`](../../src/sortyard/api/handlers.py#L3046)). The API checks the answer fits the cause and
the caller's role may give it ([`answer_checked`](../../src/sortyard/api/handlers.py#L3135)); under the shipped
default policy only an admin may close a grave finding, and an adopted policy may grant it to an operator. `change-spec`, `re-scope` and `relink`
write a new input version first. The answer reaches the workflow as a signal and the item moves
on. A request sent while the item works interrupts the stay between Jobs; nothing reaches a
running agent.

## 10. Merge

**State:** `merging`. **Owner:** `merge-adapter`, [`MergeAdapter`](../../src/sortyard/lane/github.py#L1000).

The adapter merges the commit that was reviewed, or that commit with only GitHub-made merges
of the base branch on top (a moved base does not need another review;
[`MergeAdapter._reviewed`](../../src/sortyard/lane/github.py#L1053)). Commits no review saw send
the item back to `reviewing` for a diff review; a conflict sends it to `fixing`. On `merged`
the record step collects every remaining Job before recording the end (its call to
[`Launcher.collect_all`](../../src/sortyard/lane/worker.py#L2397)), and the ledger records
lifecycle `merged`.
**The item's workflow ends here.**

## 11. After the merge: pin, install, verification

**Not in this repo.** On the estate this is the follower
([Operations](operations.md#the-follower-and-pins)):

1. sortyard `main`'s `publish.yml` pushes `ghcr.io/sortyard/sortyard:<commit>`.
2. The follower opens a pin PR in `noncelogic/estate-gitops` moving `sortyard-onprem/source.yaml`
   and the mirrored digests to the commit; if `services/worker.py` changed it first builds the
   estate worker image (SY-DEC-044) and holds the PR until that succeeds.
3. When estate `test` is green and one Codex review approves the exact head, the follower
   squash-merges the PR.
4. The follower runs `helm upgrade --atomic`, waits for the kernel rollout, and checks `/readyz`
   (and the Codex sandbox when the worker image changed). A failure rolls back to the last good
   revision and files a backlog entry.
5. Verification on a real run is done by people today: a fix checklist item is ticked only once
   it is merged, installed **and** seen working on a real run. The canary
   (`sortyard-kernel/canary.sh`) is run by hand.

## Withdrawal

A `withdraw` answer (or the escalation default) ends the item in `withdrawn`. Its Jobs are
collected before deletion with no time limit (R4), and [`PullCloser`](../../src/sortyard/lane/withdrawn.py#L105)
comments the reason on the open pull request and closes it, keeping the branch.

## The states

From [`item_states.toml`](../../src/sortyard/kernel/item_states.toml) (version 9).

| State | Owner | Meaning |
|---|---|---|
| `planning` | dependency-planner | Probe the item's needs; holds no slot |
| `admitted` | scheduler | In the queue for a lane slot |
| `building` | executor | Build the change in a Job |
| `checking` | ci-adapter | CI on the build |
| `reviewing` | reviewer | Full review; later visits verify or review a diff |
| `fixing` | executor | Answer every review finding |
| `fixing-checks` | executor | Fix red CI before review |
| `checking-after-fix` | ci-adapter | CI on the fix |
| `merging` | merge-adapter | Merge the reviewed commit |
| `waiting` | need | A missing need or capacity; holds no slot; returns to planning |
| `waiting-on-ci`, `waiting-after-fix` | need | The CI provider is down |
| `waiting-on-base`, `waiting-on-base-after-fix` | need | The base branch is red |
| `decision` | decision-service | A stop the policy may answer |
| `escalated` | person | A stop for a person; holds no slot; 24 h, then withdraw |
| `merged` | — | End |
| `withdrawn` | — | End; its pull request is closed |
