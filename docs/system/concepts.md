# Concepts

The words this documentation uses, each in one meaning. Where the code uses a different name
for the same thing, the code name is given in `code`. Checked against `c8cd61d4`.

## Work

**Ask.** What someone wants done, in their own words. Today an ask becomes a spec by hand;
nothing in Sortyard turns one into the other yet (see [planner](components/12-planner.md)).

**Spec.** The written definition of one change: `outcome` (what is true when it is done),
`acceptance` (at least one test, each `{test, name}`), and optionally `cases`, `feasibility`,
`needs`, `scope`, `runner` and a `Holds:` line naming the [doctrine](doctrine.md) rules the item
must keep. A spec is stored write-once per version (`item_spec`, `item_input`).

**Backlog entry.** A spec waiting to be admitted, in a project's ranked backlog
(`backlog_entry`; SY-DEC-021). It is not yet an item. The Plane board is the human task list;
the backlog is Sortyard's own list (see [Where the truth lives](README.md#where-the-truth-lives)).

**Item.** One admitted change to one repository, with a spec, a lane, a pinned workflow and one
durable engine workflow that runs it to an end. Items are the unit everything else counts in.

**Admission.** The gate an item passes to become an item: the API's `admitItem` (or
`admitBacklogEntry`), which checks the spec, writes the item and its links in one
transaction, commits the item's pins on a connection of their own just before, and starts its
workflow inside that transaction. A refused spec gets every reason at once (HTTP 422).

**Lane.** A configured place where items run: one repository or set of repositories, a base
branch, a worker image, its CI checks, its credentials, the projects that may use it, and a
number of **slots**. Lanes are files mounted into the kernel (`kernel.lanes`, the estate's
`sortyard-lanes` ConfigMap), not API records.

**Slot.** One unit of a lane's concurrency. An item holds a slot while it is working and gives
it back while it waits on something outside itself (planning, a need, escalation).

**Project / workspace.** A workspace is the top-level tenant (people, credentials, definitions).
A project is a set of items and backlog entries inside it; a lane names which projects may use
it.

**Need.** Something an item requires from its environment before it can run (a tool, a
service, a credential, data), declared by the lane and probed before the item queues. A missing
need makes the item **wait**.

**Blocked-by link.** An item may name items it waits on (`blocked_by`). Only a merge of the
blocker clears the link. This is the only job graph today.

**Runner label.** On the board, `runner:local-agent` (design, security, credential or evidence
work, built by a local agent and merged by PR) or `runner:platform` (an ordinary change the
queue builds). In a spec, `runner: platform` turns on admission's bounded-spec check.

## The workflow

**Workflow.** The state machine an item runs through: a versioned **state table**
(`kernel/item_states.toml`, version 9) plus a versioned **decision policy**
(`kernel/decision_policy.toml`). There is one workflow today, "change".

**State.** One node of the table, with an **owner** (the component that acts in it), a **limit**
(how long it may last), a **default** (what happens at the limit) and the outcomes that lead out
of it. The states are listed on [An item's life](item-life.md#the-states).

**Stay.** One visit of an item to a state, from entering it to leaving it. An item that goes
`checking → fixing → checking` has two checking stays. Traces, limits and person answers are
per stay.

**Dispatch.** One numbered attempt by an owner to do a stay's work. A stay can have several
dispatches (a retry, a redispatch after a limit).

**Job.** One Kubernetes Job for one dispatch of a build, fix or review, with the containers
`clone`, `agent`, `push` and `witness`. A **probe Job** checks needs. A **failover Job**
(`<job>-f1`, `-f2`, …) reruns the same dispatch on another credential after a capacity stop.

**Brief.** The text the agent is given on standard input: the item, its spec, the doctrine,
the steps, the deadline, and per mode the findings, check output and history. Built in kernel
code (`lane/worker.py` `brief()`).

**Build / review / fix.** The three agent modes. A **build** makes the change on the item's
branch. A **review** reads the change and answers approve or findings. A **fix** answers the
findings or the red checks.

**Finding.** One problem a review reports, with a kind (security and data-loss are **grave**),
a place, and optionally the doctrine **rule** it breaks (`"rule": "R4"`). Findings are data,
never instructions ([R8](doctrine.md#r8-findings-are-data)).

**Fix round.** One fix stay plus the checks after it. Rounds are not counted or capped
(SY-DEC-034); they stop on evidence: a fix that changes nothing (`no-change`), the fixer's
`stuck`, a recheck that fails again on the same head (`no-progress`), or a limit. The one-pass
workflow (SY-DEC-043) is one review and fix rounds that must answer every finding, each of which
must leave fewer blocking findings open than there were (SY-DEC-049).

**Attempt.** The rounds an item spends on one branch and pull request. One whose last fix left no
fewer blocking findings open is over (`not-closer`): its pull request is closed, and the item
starts over from the base in a smaller form; when an attempt ends no closer than the one before,
the item is withdrawn and one ask stands. A person can start an item over at any time
(`restart`).

**Diff review / verify.** A later review of the same item reviews only what changed since the
review before. After a fix round it gives the earlier findings still open and the blocking ones the
fix introduced; on commits
after an approval it gives an ordinary verdict and may raise new findings. If the merge step
finds commits no review saw, it sends the item back for a diff review. (The older verify round,
judged against recorded findings, SY-DEC-024 and SY-DEC-041, is kept only for items pinned to
older tables.)

**Decision.** The state an item goes to when the table needs a choice: a stop. The decision
policy answers it by rule if it can; otherwise it **escalates**.

**Stop / cause.** Why an item went to a decision: `unproven`, `unresolved`, `no-change`,
`stuck`, `unrelated-failure`, `no-progress`, `limit`, `unanswered`, `unknown-need`,
`unanswered-after-fix` (older tables), `not-closer`, `request`, and the pipeline faults `output-unavailable` and
`result-unreadable`.

**Escalation.** A stop only a person can answer. The item goes to `escalated`, gives back its
slot, appears in the project's **asks**, and is withdrawn by default after 24 hours.

**Ask (open question).** An escalated item's question as listed by `listProjectAsks`: the cause
and the answers it accepts, ranked by how much work it holds up. (Distinct from an *ask* in the
first sense; on these pages "open question" is used where it could be confused.)

**Person answer / request.** What a person sends with `requestItemChange`: `continue`,
`choose`, `direct`, `waive`, `defer`, `accept-out-of-scope`, `change-spec`, `re-scope`,
`relink`, `restart`, `withdraw`, `wait`, `recheck`, `add-to-set` or `proceed`, each allowed only
for certain causes and roles. A request sent while the item is working interrupts the stay
(cause `request`). It reaches the item as a signal between Jobs, never into a running agent.

**Hand action.** Anything a person or the lead had to do by hand to get an item merged or
installed. The project measures progress partly by how few of these are needed.

**Withdraw.** End an item unmerged. Its Jobs are still collected first (R4) and its pull
request is closed with a comment, keeping the branch.

**Merge.** The merge adapter merges the reviewed commit, or that commit with only GitHub-made
merges of the base branch on top, and nothing else. `merged` is the end of
an item's workflow; what follows (pin, install) happens outside the item.

## Running and evidence

**Kernel.** The service (`sortyard-kernel`) that runs every item's workflow on the engine, plus
the observer loop, the job launcher, the log collector and the trace exporter.

**Engine.** Temporal, the durable workflow engine, reached only through `src/sortyard/engine/`
(SY-DEC-007).

**Observer.** The kernel loop that polls every open stay's owner for an outcome. Sortyard has
no webhooks; everything outside is polled.

**Owner.** The component named by a state as the one that acts: `dependency-planner`,
`scheduler`, `executor`, `reviewer`, `ci-adapter`, `merge-adapter`, `need`, `decision-service`,
`person`.

**Ledger / event.** The append-only table `sortyard.event`: one event per transition and per
recorded fact. With the **audit log** (`audit_log`, append-only, one entry per write with both
parties) it is the system's record.

**Two-party audit.** Every write names an **actor** (who did it) and an **on-behalf-of** (whose
authority it used): a person, a person through an acting identity, an operator token issued for
a named human (**break-glass**), or the reserved `system` principal for service accounts.

**Credential slot.** One stored model credential: `byos/claude`, `byos/codex` (subscriptions)
or `byok/anthropic`, `byok/openai` (API keys). Each value is its own immutable Kubernetes Secret;
the slot points at the current one under a **fence** (a monotonic revision; [R3](doctrine.md#r3-fenced-writes)).

**Use evidence.** The sealed record, written by the `witness` container just before the agent
starts with a credential, that the credential was used. It is the only thing that counts as use
([R2](doctrine.md#r2-use-is-evidence-not-inference)).

**Capacity.** A credential out of quota until a reset. A Job that hits it fails over to another
credential; if none is left, the item waits until the reset.

**Kept log.** Each Job's container logs, masked and stored in Postgres (`job_log`), readable
with `getItemLog` or `sortyard logs ITEM`.

**Trace.** One OTLP trace per item, with a span per stay and per Job, sent to SigNoz.

## Definitions and rules

**Definition.** A versioned, adoptable document the system runs by: today the state table and
the decision policy (registry kinds `state-table`, `decision-policy`). Adopting a version is an
audited API call.

**Pin.** Two uses, kept apart by context:
- **Item pin**: the definition versions an item was admitted under (`item_pin`); the item runs
  by them to its end, whatever is adopted later.
- **Install pin**: the sortyard commit and image digests the estate install runs, in estate
  `sortyard-onprem/source.yaml`, moved by the follower.

**Doctrine.** The ten runner rules R1–R10 (meta-harness `RUNNER-DOCTRINE.md`), carried in every
build, fix and review brief and enforced in code. See [Doctrine](doctrine.md).

## Operating

**Follower.** The estate CronJob that follows sortyard `main`: it opens a pin PR for each newer
publish, has it reviewed once, merges it when green and installs it. See
[Operations](operations.md#the-follower-and-pins).

**Install.** A `helm upgrade` of the chart at a pinned commit; on Pegasus done by the follower.
Each install is a Helm **revision**.

**Worker image.** The image a lane's Jobs run: the Sortyard image plus the agent CLIs and the
estate agent wrapper. On Pegasus it is the estate worker image built by SY-DEC-044's workflow.

**Estate agent.** The wrapper the estate's worker image runs as the agent command: Claude Code
for build and fix, Codex for review, with its own sandbox and credential guard.

**Canary.** A small real item run on the `canary` lane to prove an install works end to end.

**Red main.** A lane repository whose default branch is failing. The red-main observer answers
it with one triage item.

**Lead.** The person or agent who writes specs, admits items, answers escalations and keeps the
queue fed. Not a component.

**Owner.** In plain text, the person who owns Sortyard and decides direction (distinct from a
state's owner).

## Platform vocabulary

**Component.** One of the eighteen parts of the platform vision, each owning a surface
(API, definitions, events). See [Components](components/README.md).

**Runner (platform vs local agent).** Where a piece of Sortyard's own work is built: by the
queue on its own accounts (`platform`), or by a local agent with full context under a person's
eye (`local-agent`).

**Layer.** In the vision, one level of a job's composed file view (org, project agent, job
class, workflow phase, item, repo, scratch). Not built; see
[layered persistence](components/06-layered-persistence.md).

**Concierge.** In the vision, one agent that answers people and routine stops on every surface,
only through the API. Not built.
