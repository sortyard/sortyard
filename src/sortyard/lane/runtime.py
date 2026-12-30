"""The lane runtime: every owner of the shipped table, and how each one's work is observed.

`build` puts the pieces of a lane together on one database, one GitHub port and one jobs port
(HARNESS-V3 section 6, phase 1): the scheduler, the planner (the preflight too, for items on a
table with it; G3) with its probes and its gap registry and result sink in Postgres, the worker
launcher, the ci-adapter and the
merge-adapter, the decision policy and the ledger recorder. Each owner finds an item's lane,
repository, base branch, needs and spec in what admission stored. The result registers on an
engine worker (`Runtime.register`, which refuses a table owner it has no function for) and
gives the observer its looks (`Runtime.observer`).

Three things happen here that no single adapter owns:

- **The pull request.** When a build or a fix is observed as done and the item's branch has no
  open pull request, the runtime opens one, with the item's title and a body naming the item,
  before the outcome is sent. Finding it first, and looking again when GitHub refuses the
  create, keeps that to one pull request however often it runs. One found closed unmerged in
  checking or merging is opened again in that pass, once; closed again or refused, a finding.
  The branch is the item's for its admission (`branch_of(item, admission)`), never one an
  earlier admission's pull request (merged, closed or open) is on, or, once the item has
  pushed, the one its latest push record names (`ItemSpec.pushed`); and a checking or merging
  look that finds no pull request for it opens one, or ends the stay naming the missing one.
- **A wait that closed while no one was told.** The need's look asks the gap registry whether
  every gap item the item waits on has closed, so an item whose `closed` was lost (the service
  stopped between closing the gap item and telling the item) still returns to planning (to
  preflight, on a table before G3).
- **A model account out of capacity.** Entering a wait on model-capacity writes one escalation
  Event for the lane's capacity episode (its lane and the reset its worker gave, or the hour the
  wait ends when none was given), naming the reset, whichever of the lane's items records it
  first (SY-V3-MODEL-CAPACITY-WAIT, SY-DEC-017).
- **An item that ends without merging** (withdrawn). A terminal state has no owner and no open
  stay, so the record step, retried until it succeeds, cleans up: it records what the item left
  (its branch; its pull request open, merged, closed or none), then deletes its Jobs and per-job
  secrets. When GitHub was not read it records after them, so that a retry reads again, until
  `UNREAD_FIRST_AFTER`: then "not read" is recorded first, and the item ends and frees its slot.
  No look is made for a stay the item has left, so a pass that read it before does not merge.
  A delete refused past `CLEANUP_ESCALATE_AFTER` writes one escalation Event with the error,
  and the step stops: its Jobs, already collected, are left to whoever answers it
  (SY-V3-CLEANUP-ESCALATES). A Job whose results are not collected yet, or a sweep that
  failed before it collected them (its Jobs not listed), is never left: the step is retried
  until it is (escalated once past the limit too).
- **A withdrawn item's open pull request** (12-08 trial). `Runtime.closer`, a loop beside the
  observer, comments on it with why the item was withdrawn and closes it, once
  (`sortyard.lane.withdrawn`); items withdrawn before it are closed by the same pass.
- **Each item's trace** (I123, the traces addendum). The launcher keeps each Job attempt
  (`sortyard.lane.traces.JobTraces`; listItemRuns' `job` reads it too), and with a tracer
  `Runtime.exporter`, a loop beside the observer, sends an item's trace once it has ended. The
  record step does nothing for it.
- **The run of a model stage** (SY-DEC-028 (3), build entry 4). A transition into building,
  fixing or reviewing binds the stay's run (`stage_run`, which the kernel service gives:
  `credential_precedence.record_stage_run`, outside the counted packages: the
  person's granted request that sent the item there, else the item's latest run, else whoever
  admitted it) and resolves the credential it would run on; the binding and the credential's
  id and scope go on the recorded transition (`detail.stage_run`). Resolved, not enforced.
  Its Event names the run's parties (SY-DEC-028 (4).1): the item workflow sending the item
  there (an automatic fix after a review names its own inherited run), or taking it out on an
  outcome, on behalf of the principal the run is bound to, with its acting identity and the
  run's id, read from that stay's own run, not from the item's latest activity. What the
  worker did is recorded from its Job's own result (`worker_acts`): its push when the result
  names a pushed head, a failed result's too, and its report, as the worker's service account.
- **A decision the table may not answer** (SY-V3-CHURN-BOUNDED). An item that enters a state
  owned by a person (escalated) is recorded with one escalation Event per stay. The person's
  owner dispatches nothing. Only a person-owned merging stay is polled for an external GitHub
  merge of its checked head; it never makes the merge. Other person stays take decision requests.
  On a table of version 3
  (SY-V3-ESCALATION-FREES-SLOT) the item also gives its lane slot back as it enters, so the next
  queued item can be dispatched; an answer takes it back through the scheduler. From level 9
  the table says which stays do (`slot = "release"`), and one whose table gives a window
  (`slot = { release-after = "<duration>" }`, sy-escalated-slot-grace) keeps the grant as it
  enters and records when the window ends on it (`slot`); the scheduler gives it back then.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg

from sortyard.engine import Engine, Registry
from sortyard.kernel import admission, asks, command_ref, drain, states
from sortyard.kernel import policy as policies
from sortyard.kernel.capabilities import REPOSITORY, SECRET, Lane
from sortyard.kernel.item import (
    BRINGS,
    ENDED,
    JOB_ENDED,
    JOB_STATS,
    LIMIT_STATUS,
    PERSON_OWNER,
    PULL_AT_APPROVAL,
    START_OVER,
    Decide,
    Owner,
    Payload,
    Record,
    register,
)
from sortyard.kernel.ledger import ACTOR, Ledger
from sortyard.kernel.observer import Look, Observer
from sortyard.kernel.preflight import (
    CAPACITY_NEED,
    CHECKER_OWNER,
    NEED_OWNER,
    Planner,
    Probe,
    TaskNeeds,
)
from sortyard.kernel.scheduler import SCHEDULER_OWNER, Scheduler
from sortyard.kernel.states import (
    AUTHOR_OWNER,
    DELIVERY_REVIEWER_OWNER,
    StateTable,
    from_record,
    merged_states,
    noncode_active,
)
from sortyard.kernel.store import (
    Connect,
    Items,
    ItemSpec,
    JobLogs,
    PgGapRegistry,
    StoredReruns,
    merged_of,
    pins_ready,
    read_log,
)
from sortyard.lane import worker
from sortyard.lane.github import (
    BASE_GREEN,
    BRANCH_UNKNOWN,
    CHECKS_GREEN,
    CI_OWNER,
    DEPENDENCY,
    MERGE_OWNER,
    BranchUnknown,
    CiAdapter,
    Flakes,
    GitHub,
    GitHubError,
    MergeAdapter,
    Observation,
    Outage,
    PushAdapter,
    RepositoryProbe,
    Target,
    base_green,
    branch_of,
    missing_pull,
    observe_external_merge,
    refused,
)
from sortyard.lane.joblog import READ_CAP, LogCollector, Mask
from sortyard.lane.jobs import DISPATCH_LABEL, RUNNING, DeleteRefused, Jobs, JobsError
from sortyard.lane.traces import JobTraces, Metrics, Spans, TraceExporter
from sortyard.lane.withdrawn import PullCloser
from sortyard.lane.worker import (
    BUILD,
    DESIGN_REVIEWER_OWNER,
    DESIGNER_OWNER,
    EXECUTOR_OWNER,
    FIX_DIFF_REVERSE,
    FIX_DIFF_RULE,
    REVIEWER_OWNER,
    SPEC_OWNER,
    Launcher,
    Work,
    WorkerConfig,
    full_bodies,
)
from sortyard.lane.worker import probes as worker_probes

# The outcomes of a worker that mean a change is on the item's branch.
BUILT, APPROVED_OUTCOME = "built", "approved"
PUSHED = frozenset({BUILT, "fixed"})
NO_CHANGE = "no-change"  # a build or fix that pushed nothing
UNREAD_FIRST_AFTER = 300.0  # seconds since the withdrawal (see the module's docstring)
CLEANUP_ESCALATE_AFTER = 900.0  # seconds since it ended: a refused cleanup is escalated, once
_IN_STATE = "SELECT 1 FROM sortyard.item WHERE (workspace_id, id, state) = (%s, %s, %s)"
_FREE_SLOT = "DELETE FROM sortyard.item_slot WHERE (workspace_id, item_id) = (%s, %s)"
# A grant kept through a short wait (sy-escalated-slot-grace), written in the transaction that
# records the stay (`Ledger.record`'s `then`), so leaving the stay and keeping the grant are one.
# `release_at`: when the window ends (past it the grant counts as free, and the scheduler's sweep
# gives it back). `release_paused`: the window of a stay a decision interrupted, kept for the
# stay's return (a resumed stay keeps its window, never a new one) and dropped when the item
# goes on elsewhere. Past times are read with the clock, not the transaction's start.
_SLOT_DUE = (
    "DELETE FROM sortyard.item_slot WHERE (workspace_id, item_id) = (%s, %s)"
    " AND COALESCE(release_at, release_paused) <= clock_timestamp()"
)
_SLOT_WINDOW = (  # entering a timed stay: the earliest window it has, never a renewed one
    "UPDATE sortyard.item_slot SET release_paused = NULL, release_at = LEAST("
    "   COALESCE(release_at, release_paused), %s::timestamptz + make_interval(secs => %s))"
    " WHERE (workspace_id, item_id) = (%s, %s)"
)
_SLOT_RESUMED = (  # back to the stay a decision interrupted: its own window again
    "UPDATE sortyard.item_slot SET release_at = COALESCE(release_paused, release_at),"
    "   release_paused = NULL WHERE (workspace_id, item_id) = (%s, %s)"
)
_SLOT_ENDED = (  # a window that has ended: given back
    "DELETE FROM sortyard.item_slot WHERE (workspace_id, item_id) = (%s, %s)"
    " AND release_at <= clock_timestamp()"
)
_SLOT_PAUSED = (  # a decision on the stay: the window waits for where the decision sends it
    "UPDATE sortyard.item_slot SET release_paused = release_at, release_at = NULL"
    " WHERE (workspace_id, item_id) = (%s, %s) AND release_at IS NOT NULL"
)
_SLOT_KEPT = (  # left in time: the grant is the item's until it ends, as any grant
    "UPDATE sortyard.item_slot SET release_at = NULL, release_paused = NULL"
    " WHERE (workspace_id, item_id) = (%s, %s)"
    "   AND (release_at IS NOT NULL OR release_paused IS NOT NULL)"
)
_STAY_RUN = (
    "SELECT detail -> 'stage_run' FROM sortyard.item_run"
    " WHERE (workspace_id, item_id, sequence, state) = (%s, %s, %s, %s)"
)
#: Binds and resolves a model stage's run: (tenant, item, stage, dispatch, requested by) ->
#: what the transition records of it, or None (no binding).
StageRun = Callable[[str, str, str, int, Any], Mapping[str, Any] | None]
#: Writes what a person's answer brings (connection, tenant, item, the granted request) as the
#: item's next input version.
Amend = Callable[[psycopg.Connection[Any], str, str, Mapping[str, Any]], None]


# The pull request an attempt that ended leaves (migration 0061), for the closer beside the
# observer (`sortyard.lane.withdrawn`). Once per attempt.
_ATTEMPT_LEFT = (
    "INSERT INTO sortyard.attempt_pull"
    " (workspace_id, item_id, attempt, repository, branch, reason)"
    " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (workspace_id, item_id, attempt) DO NOTHING"
)


def leave_attempt(
    conn: psycopg.Connection[Any], transition: Payload, spec: ItemSpec, branch: str
) -> None:
    """Hand the pull request on `branch`, that of the attempt this stay leaves behind
    (SY-DEC-049), to the closer: in the transaction that records the stay, so an attempt that
    starts over never leaves one open unnoticed. Nothing on a database without migration 0061."""
    if not conn.execute("SELECT to_regclass('sortyard.attempt_pull') IS NOT NULL").fetchone()[0]:  # type: ignore[index]
        return
    detail = transition["detail"]
    # Published on the pull request, so only text of our own: of a `not-closer` its counts, which
    # the workflow wrote, and for all else one sentence, whatever its reason quotes.
    counted = transition["decision"]["question"]["outcome"] == states.NOT_CLOSER
    why = (detail.get("reason") if counted else None) or "a new attempt was asked for"
    ended = int(detail[START_OVER]) - 1
    key = [transition["tenant"], transition["item"], ended]
    conn.execute(_ATTEMPT_LEFT, [*key, spec.repository, branch, str(why)])


def slot(conn: psycopg.Connection[Any], transition: Payload, releases: bool) -> None:
    """What entering a stay does to the item's grant (`sortyard.item_slot`).

    Run in the transaction that records the stay, and only when it records it (`Ledger.record`
    `then`): a retry of a transition already recorded changes nothing, so a late attempt can
    never rearm a window on an item that has gone on.

    A stay that releases (`slot = "release"`) gives the grant back as it enters, once a stay.
    One whose table gives a window (`slot = { release-after = "<duration>" }`,
    sy-escalated-slot-grace) keeps it and writes when the window ends (the stay's entry plus
    the window; one already running is kept, never renewed, and one that has ended gives the
    grant back): the scheduler's sweep gives it back then (`sortyard.kernel.scheduler`), and a
    restarted kernel reads the same time. A decision on the stay holds the window aside: the
    stay resumed gets it back as it was; anywhere else it sends the item, the item left in time
    and keeps the grant, with no new one. Any other stay ends a window: a grant whose window
    has ended is given back (an answer after it waits in the queue for a slot, as after a
    release); one left in time is kept, its window cleared."""
    key = [transition["tenant"], transition["item"]]
    window = transition.get("release_after")
    resumed = bool(transition.get("resumed"))
    if releases and window is not None:
        if resumed:
            conn.execute(_SLOT_RESUMED, key)
        else:
            conn.execute(_SLOT_DUE, key)
            conn.execute(_SLOT_WINDOW, [transition["entered_at"], float(window), *key])
    elif releases:
        if not resumed:
            conn.execute(_FREE_SLOT, key)
    elif transition.get("state_kind") == "decision":
        conn.execute(_SLOT_ENDED, key)
        conn.execute(_SLOT_PAUSED, key)
    else:
        conn.execute(_SLOT_ENDED, key)
        conn.execute(_SLOT_KEPT, key)


def _ended_job(reply: Payload | None) -> Payload | None:
    """A worker Job's reply, marked as from a Job that has ended (`item.JOB_ENDED`)."""
    return None if reply is None else {**reply, JOB_ENDED: True}


def _with_stats(reply: Payload, said: Payload | None) -> Payload | None:
    """`said`, what a look made of a worker Job's `reply`, with that Job's stats (JOB_STATS)."""
    if said is None or JOB_STATS not in reply:
        return said
    return {**said, JOB_STATS: reply[JOB_STATS]}


def pull_body(spec: ItemSpec) -> str:
    """The body of the item's pull request: it names the item."""
    return f"Sortyard item {spec.item}.\n\n{spec.spec.get('outcome', '')}\n"


def _pull_at_approval(stay: Payload) -> bool:
    """Whether the stay's table opens its pull request at a review's approval (sy-review-before-
    ci): the kernel says so on the stay it sends (PULL_AT_APPROVAL)."""
    detail = stay.get("detail")
    return isinstance(detail, Mapping) and detail.get(PULL_AT_APPROVAL) is True


def spec_branch(spec: ItemSpec) -> str:
    """The branch the item's work is on now (`branch_of`): its admission's, or its attempt's."""
    return branch_of(spec.item, spec.admission, spec.pushed)


def ensure_pull(port: GitHub, spec: ItemSpec) -> None:
    """Open the item's pull request unless its branch (its admission's: `branch_of`) has one
    that is open or merged."""
    PushAdapter(port).ensure(
        spec.repository,
        spec_branch(spec),
        base=spec.base,
        title=spec.title,
        body=pull_body(spec),
    )


@dataclass(frozen=True)
class Runtime:
    """The owners, looks, decision step and recorder of one kernel service."""

    owners: Mapping[str, Owner]
    looks: Mapping[str, Look]
    decide: Decide
    record: Record
    items: Items
    gaps: PgGapRegistry
    table: StateTable | None = None
    #: Keeps each dispatch's Job log (I123), a loop beside the observer; None: none is kept.
    collector: LogCollector | None = None
    #: Sends each item's trace once it has ended (I123, traces); None: tracing is off.
    exporter: TraceExporter | None = None
    #: Closes the open pull request a withdrawn item left, with the reason (12-08 trial).
    closer: PullCloser | None = None
    #: Whether each drained workspace is quiet (sy-operator-drain), once per observer pass.
    watch: drain.Watch | None = None
    #: Gives back the grants whose window has ended (sy-escalated-slot-grace), once a pass.
    sweep: Callable[[], None] | None = None
    #: The commit a ref names in a repository: what admission asks for a command item
    #: (sy-command-runs), as the API holds no GitHub credential.
    commit_of: command_ref.Resolve | None = None

    def register(self, registry: Registry) -> None:
        register(
            registry, owners=self.owners, decide=self.decide, record=self.record, table=self.table
        )
        if self.commit_of is not None:
            command_ref.register(registry, self.commit_of)

    def observer(self, engine: Engine) -> Observer:
        ticks: list[Callable[[], Any]] = []
        if self.sweep is not None:
            ticks.append(self.sweep)
        if self.watch is not None:
            ticks.append(self.watch.run_pass)

        def tick() -> None:
            failed: Exception | None = None
            for run in ticks:  # each runs whether or not one before it failed
                try:
                    run()
                except Exception as error:
                    failed = failed or error
            if failed is not None:
                raise failed

        return Observer(engine, self.items.open_stays, self.looks, tick=tick if ticks else None)


#: The items an item is blocked by that have not merged (the planner's prerequisites).
_UNMERGED = (
    "SELECT l.blocked_by FROM sortyard.item_link AS l"
    " LEFT JOIN sortyard.item AS b ON (b.workspace_id, b.id) = (l.workspace_id, l.blocked_by)"
    " LEFT JOIN sortyard.item_spec AS bs"
    "   ON (bs.workspace_id, bs.item_id) = (l.workspace_id, l.blocked_by)"
    " WHERE (l.workspace_id, l.item_id) = (%s, %s)"
    "   AND NOT COALESCE(b.state = ANY({merged}), false) ORDER BY l.blocked_by"
)


def build(
    *,
    connect: Connect,
    lanes: Mapping[str, Lane],
    github: GitHub,
    jobs: Jobs,
    config: WorkerConfig,
    probes: Mapping[str, Probe],
    choose: Callable[[str, str], Sequence[Any]],
    policy: policies.Policy | None = None,
    clock: Callable[[], float] = time.time,
    table: StateTable | None = None,
    ci_outage: Outage = lambda: None,
    credentials: worker.CredentialPool | None = None,
    mask: Mask | None = None,
    log_jobs: Jobs | None = None,
    tracer: Spans | None = None,
    meter: Metrics | None = None,
    stage_run: StageRun | None = None,
    resolved_run: worker.ResolvedRun | None = None,
    credential_use: worker.CredentialUse | None = None,
    worker_acts: worker.WorkerActs | None = None,
    filed: Callable[[str, str], Mapping[str, Any] | None] | None = None,
    layer_stack: Callable[[str, str], Mapping[str, Any] | None] | None = None,
    compose: worker.Compose | None = None,
    flakes: Flakes | None = None,
    amend: Amend | None = None,
) -> Runtime:
    """`probes` gives the probes this module cannot make: the runner pool's, and any that
    replaces the repository, secret, service or worker-image probe of the two ports. `choose`
    gives the (provider, model, effort) a tenant's stage runs on. `ci_outage` is the CI
    provider's status read: true when down, false when operational, none when not read.
    `credentials` is the pool of stored credentials Jobs run on (SY-DEC-031); none: lane
    secrets alone. `mask` is the one redaction (sortyard.redaction.masked): with it the runtime
    has a log collector that keeps each dispatch's Job log masked in the same database (I123),
    reading pods through `log_jobs` (the jobs port with its own, shorter, request timeout; else
    `jobs`); without it none is kept. `tracer` sends each item's trace (I123, traces;
    `sortyard.lane.traces`): the launcher keeps each Job attempt for it, and the runtime's
    `exporter` sends it once the item has ended; without it nothing is sent. `meter`
    takes the metric points the exporter counts as it sends each part (SY-DEC-036 item 13);
    with either, the exporter runs. Job attempts are kept with neither.
    `stage_run` binds and resolves the run of a stay in a model stage (tenant,
    item, stage, dispatch, the granted request's actor or None) and answers what the transition
    records of it, or None when the run has no binding; none: no run is bound. `filed` reads
    the review finding an item admitted from a filed backlog entry came from, by (tenant, item),
    for its brief (sy-review-findings-filed); none: no item is briefed with one.
    `flakes` is the flake registry the CI adapter re-runs a red of registered flaky tests by
    (sy-flake-two-strikes-v2; `sortyard.services.flake_registry.StoredFlakes`, given by the
    service since its ticket filing is the backlog's); none: every red is red as before.
    `amend` writes the new spec or outcome a person's restart brings as the item's next input
    version, in the transaction that records the stay it leads to (SY-DEC-049); none: such a
    restart is not recorded, and its step fails, rather than build the old spec.
    `credential_use` records each worker Job attempt's use of the stored credential it was
    made with, once the Job's own result says its agent ran on it, on behalf of its stay's run
    (`worker.CredentialUse`); none: none recorded.
    `worker_acts` records the push and report an ended Job's own result shows, on behalf of its
    stay's run (`worker.WorkerActs`); none: none recorded.
    `resolved_run` reads back what a stay's run resolved to (tenant, item, stage, dispatch):
    the launcher runs its Job on that credential alone, or makes none (`worker.Launcher`).
    `layer_stack` reads the record of the layer stack an item is pinned to (tenant, item; None:
    the image's), and `compose` gives a Job mode's layers from it: the launcher gives a Job the
    project agent layer when they compose it (sy-project-agent-layer); none: no Job gets it."""
    items, gaps = Items(connect), PgGapRegistry(connect)
    push = PushAdapter(github)  # the pull request of a pushed head (sy-branch-reuse-after-merge)
    # An operator drain in a workspace (sortyard.kernel.drain): no new worker Job there.
    paused = drain.in_force(connect)
    # Held around every worker Job's create (the launcher's and the planner's probes): refused
    # while a drain is in force, and serialized with startDrain, so a start that returned is
    # the dispatch boundary.
    gate = drain.gate(connect)

    def lane_of(tenant: str, item: str, spec: ItemSpec) -> Lane:
        return lanes[spec.lane]  # the lane file: a dependency set's only source (audit S2)

    def needs(tenant: str, item: str) -> TaskNeeds:
        spec = items.spec(tenant, item)
        lane, wanted = lane_of(tenant, item, spec), list(spec.needs)
        if states.command(spec.spec):  # the secrets it names are probed before it runs
            named = spec.spec[states.COMMAND].get("secrets") or ()
            wanted += [n for n in (f"{SECRET}:{name}" for name in named) if n not in wanted]
        return TaskNeeds(lane, tuple(wanted))

    def work(tenant: str, item: str) -> Work:
        spec = items.spec(tenant, item)
        lane = lane_of(tenant, item, spec)
        found = None if filed is None else filed(tenant, item)
        # The branch its latest push record names, else its admission's own; one that cannot be
        # read from its own push records is never guessed: no Job is made (`Launcher`).
        try:
            branch, unknown = branch_of(item, spec.admission, spec.pushed), False
        except BranchUnknown:
            branch, unknown = None, True
        return Work(
            lane, spec.repository, spec.spec, spec.base, spec.scope or None, found, branch, unknown
        )

    def target(tenant: str, item: str) -> Target:
        spec = items.spec(tenant, item)
        lane = lane_of(tenant, item, spec)
        declared = lane.repositories[spec.repository]
        resolver = getattr(lane, "resolver", None)  # a fault of the pipeline's
        try:
            branch, unknown = branch_of(item, spec.admission, spec.pushed), False
        except BranchUnknown:  # never guessed: every look by branch raises it (`reopened`)
            branch, unknown = None, True
        return Target(
            spec.repository,
            spec.base,
            declared.workflow_files,
            declared.checks,
            resolver,
            branch,
            unknown,
        )

    def write_spec(tenant: str, item: str, spec: Mapping[str, Any]) -> int | None:
        """The spec stage's spec of record, as the item's next input version (SY-DEC-045)."""
        with connect() as conn:
            return admission.specified(
                conn, tenant, item, spec, {"stage": "specifying"}, "the spec stage's spec of record"
            )

    def write_design(
        tenant: str, item: str, design: Mapping[str, Any], based_on: Mapping[str, Any]
    ) -> int | None:
        """The design workflow's design, on the item's spec as its next input version
        (SY-DEC-046)."""
        with connect() as conn:
            return admission.designed(
                conn, tenant, item, design, based_on, {"stage": "designing"}, "the item's design"
            )

    def write_deliverable(
        tenant: str,
        item: str,
        dispatch: int,
        deliverable: Mapping[str, Any],
        based_on: Mapping[str, Any],
    ) -> int | None:
        """The non-code workflow's one delivery writer (sy-noncode-delivery-jobs): a draft's
        deliverable, or its acceptance stamp, on the item's spec as its next input version,
        inside `Items.holding_open`'s transaction (its FOR SHARE item-row lock held through
        commit) and under the `based_on` guard. None: the stay closed, or the spec moved on."""
        with items.holding_open(tenant, item, dispatch) as hold:
            if not hold:
                return None
            by = {"stage": "drafting", "dispatch": dispatch}
            return admission.designed(
                hold.conn,
                tenant,
                item,
                deliverable,
                based_on,
                by,
                "the item's deliverable",
                key="deliverable",
            )

    def pinned_table(tenant: str, item: str) -> StateTable | None:
        """The state table the item is pinned to (`sortyard.item_pin`), or None when it has
        none: before migration 0021, or admitted before items were pinned."""
        with connect() as conn:
            if not pins_ready(conn):
                return None
            row = conn.execute(
                "SELECT table_record FROM sortyard.item_pin"
                " WHERE workspace_id = %s AND item_id = %s",
                (tenant, item),
            ).fetchone()
        return None if row is None or row[0] is None else from_record(row[0])

    launcher = Launcher(
        choose=choose,
        jobs=jobs,
        lookup=work,
        tokens=lambda repository, permissions: github.token(repository, permissions).value,
        config=config,
        clock=clock,
        credentials=credentials,
        reviewed=items.reviewed_head,
        reviewed_commit=items.reviewed_commit,
        refused_head=getattr(items, "refused_head", None),
        briefed=getattr(items, "briefed", None),
        late_stats=getattr(items, "late_stats", None),
        command_tries=getattr(items, "command_tries", None),
        revoke=github.revoke,
        current=items.stay_open,
        holding=items.holding_open,
        serial=items.serial,
        last_findings=getattr(items, "last_findings", None),
        fix_rounds=getattr(items, "fix_rounds", None),
        earlier_attempts=getattr(items, "earlier_attempts", None),
        scope_growth=getattr(items, "last_scope_growth", None),
        scope_accepted=getattr(items, "scope_accepted", None),
        redesign=getattr(items, "pending_redesign", None),
        design_revisions=getattr(items, "design_revisions", None),
        mask=mask,
        # Kept with no tracer or meter too: listItemRuns says from it which dispatches ran a Job.
        traced=JobTraces(connect),
        resolved=resolved_run,
        used=credential_use,
        acted=worker_acts,
        full_log=lambda tenant, item, dispatch, job: full_log(tenant, item, dispatch, job),
        whole_result=lambda tenant, item, dispatch, job, digest: whole_result(
            tenant, item, dispatch, job, digest
        ),
        drained=lambda tenant, item, dispatch, job, status=None: log_drained(
            tenant, item, dispatch, job, status
        ),
        collected=lambda tenant, item, dispatch, job: log_collected(tenant, item, dispatch, job),
        gate=gate,
        write_spec=write_spec,
        write_design=write_design,
        write_deliverable=write_deliverable,
        pinned_table=pinned_table,
        layer_stack=layer_stack,
        compose=compose,
        # The fix brief's CI failures, read once per brief by the CI adapter made below
        # (sy-fix-brief-carries-ci-failures).
        ci_failures=lambda tenant, item: ci.head_failures(tenant, item),
        # Masked as every kept line is; without the mask no log is kept, nor this line.
        note=None
        if mask is None
        else (
            lambda tenant, item, dispatch, text: JobLogs(connect).note(
                tenant, item, dispatch, mask(text)
            )
        ),
    )
    merged = merged_states(table)

    def prerequisites(tenant: str, item: str) -> tuple[str, ...]:
        """The items this one is blocked by that have not merged, each in its own pinned
        table's merged states (as the scheduler reads them)."""
        with connect() as conn:
            rows = conn.execute(
                _UNMERGED.format(merged=merged_of("bs", pins_ready(conn))), (tenant, item, merged)
            ).fetchall()
        return tuple(row[0] for row in rows)

    def marked(tenant: str, item: str) -> bool:
        """Whether the item is on the non-code route (`states.noncode_active`): its planning
        reads its repository and writes no ref (sy-noncode-route)."""
        return noncode_active(items.spec(tenant, item).spec, pinned_table(tenant, item))

    repository = RepositoryProbe(github, marked=marked)

    # The planner (G3) is the preflight too: an item pinned to a table with preflight keeps it.
    preflight = Planner(
        prerequisites=prerequisites,
        lookup=needs,
        probes={
            REPOSITORY: repository,
            **worker_probes(
                jobs,
                config,
                credentials,
                choose=lambda tenant: launcher.choice(tenant, BUILD),
                gate=gate,
            ),
            **probes,
        },
        gaps=gaps,
        sink=items.record_probe,
    )

    scheduler = Scheduler(connect, lanes, table)
    # The merge adapter's refusal count lives in the merging stay's saved detail, and the CI
    # adapter's count of looks that could not read a red head's output in the checking stay's.
    ci, merge = (
        CiAdapter(
            github,
            target,
            ci_outage,
            count=lambda stay, key, head, said: items.count_in_stay(stay, key, head, said),
            durations=lambda repository, base, head, runs: items.record_durations(
                repository, base, head, runs
            ),
            reruns=StoredReruns(connect),
            flakes=flakes,
        ),
        MergeAdapter(
            github,
            target,
            count=lambda stay, key, head, said: items.count_in_stay(stay, key, head, said),
            reviewed_of=items.reviewed_commit,
            saved=lambda stay: items.stay_detail(stay),
            queue_of=lambda tenant, item, head: items.queue_head(tenant, item, head),
            keep_queue=lambda *kept: items.keep_queue(*kept),
            flakes=flakes,
        ),
    )

    def worked(stay: Payload) -> Payload | None:
        """The executor's look. A Job that reported a change pushed gets its branch's pull
        request opened, so checks run on it. When GitHub refuses to open one (`refused`), the
        stay ends by its failure route with a reason naming the missing pull request; an answer
        that may pass is raised, and the next look tries again."""
        reply = launcher.observe(stay)
        if reply is not None and reply["outcome"] == NO_CHANGE:
            return _with_stats(reply, _green_or(stay, reply))
        if reply is None or reply["outcome"] not in PUSHED:
            return reply
        if reply["outcome"] == BUILT and _pull_at_approval(stay):
            # sy-review-before-ci: the build goes to its review first; opening the pull request
            # would start CI on a head no review has seen. It opens at the review's approval.
            return reply
        return _with_stats(reply, _opened(stay, reply))

    def reviewed(stay: Payload) -> Payload | None:
        """The reviewer's look. On a table whose build goes to its review first, an approval
        opens the item's pull request (PULL_AT_APPROVAL), so its CI first runs on that head."""
        reply = launcher.observe(stay)
        if reply is None or reply["outcome"] != APPROVED_OUTCOME or not _pull_at_approval(stay):
            return reply
        return _with_stats(reply, _opened(stay, reply))

    def _opened(stay: Payload, reply: Payload) -> Payload | None:
        """Open the item's pull request (unless open or merged) for a Job's reply; a refusal
        ends the stay by its failure route, an answer that may pass is raised.

        Only for a stay still open, asked after the reply was read (sy-flaky-merge-gate-case-2):
        a look that passed the observer's state check can read its Job after the first look's
        outcome was recorded, and the reply is then read against that outcome (a review's
        findings, now the item's last verdict, make the same Job's verdict read as an approval
        of a fix's diff). Its stay has closed (its outcome and the item's move are one write),
        so this answers nothing and opens no pull request: CI never starts on a head the review
        gave findings on. The stay is held open while the pull request is opened, so an item
        that starts over (or ends) leaves its branch only once that is done: whoever closes what
        the branch left (`withdrawn.PullCloser`) finds it (SY-DEC-049)."""
        with items.holding_open(
            str(stay["tenant"]), str(stay["item"]), int(stay["dispatch"])
        ) as open_now:
            return _pull_opened(stay, reply) if open_now else None

    def _pull_opened(stay: Payload, reply: Payload) -> Payload:
        spec = items.spec(str(stay["tenant"]), str(stay["item"]))
        if spec.repository not in lanes[spec.lane].repositories:
            # Admitted under an adopted dependency set (before audit S2): the lane file is
            # the only source now, and it does not declare this repository. No token is
            # asked for and no pull request opened.
            raise ValueError(
                f"lane {spec.lane!r} does not declare {spec.repository}: no pull request"
            )
        try:
            ensure_pull(github, spec)
        except BranchUnknown as unknown:  # never guessed: the item stops for a person
            said = f"{unknown} (the Job reported {reply['outcome']})"
            return {"outcome": ENDED, "detail": {"reason": said[:500], "route": "failure"}}
        except GitHubError as error:
            if not refused(error):
                raise  # may pass: the next look reads the ended Job again
            missing = missing_pull(spec_branch(spec), error).detail
            said = f"{missing['reason']} (the Job reported {reply['outcome']})"
            return {"outcome": ENDED, "detail": {**missing, "reason": said[:500]}}
        return reply

    def _green_or(stay: Payload, reply: Payload) -> Payload:
        """A fix's no-change on a head whose required checks have all passed since the fix was
        sent (sy-no-change-green-to-review): the stay ends checks-green, and the table takes the
        item on to its review with that head, no decision. Only a stay whose table takes the
        outcome is answered so, and only a fix sent for failed checks: its stay carries the
        failed checks' names (`failed`, as a red check's outcome gives them) and no review
        findings. A fix sent for anything else (a merge conflict, a review's findings) keeps its
        no-change, whatever the checks say, as does a head still red, pending or moved, or
        checks that cannot be read: it goes to the decision as before. The outcome carries the
        green record (pull request, head, passed checks) a green check's would."""
        detail = stay.get("detail")
        detail = detail if isinstance(detail, Mapping) else {}
        offered, handed = detail.get("outcomes"), detail.get("findings")
        failed = detail.get("failed")
        head = (reply.get("detail") or {}).get("head")
        if (
            not isinstance(offered, list)
            or CHECKS_GREEN not in offered
            or (isinstance(handed, list) and handed)
            or not (isinstance(failed, list) and failed)  # no failed check: not a red's fix
            or not isinstance(head, str)
        ):
            return reply
        try:
            green = ci.head_green(str(stay["tenant"]), str(stay["item"]), head)
        except (GitHubError, LookupError):
            green = None  # unread: the no-change stands, and a person decides as before
        if green is None:
            return reply
        said = {"reason": f"no-change on head {head}, whose required checks have passed"}
        return {"outcome": CHECKS_GREEN, "detail": {**reply["detail"], **green, **said}}

    def reopened(adapter: CiAdapter | MergeAdapter, stay: Payload) -> Payload | None:
        """The adapter's look, which opens the pull request of a pushed head that has none, with
        the stay held open as in `_opened`: never one for a branch the item left meanwhile."""
        tenant, item = str(stay["tenant"]), str(stay["item"])

        def held() -> AbstractContextManager[Any]:
            return items.holding_open(tenant, item, int(stay["dispatch"]))

        spec = items.spec(tenant, item)
        # A pushed head with no pull request is never left waiting: one is opened, or the stay
        # ends naming the missing pull request (sy-branch-reuse-after-merge). An admission whose
        # branch cannot be read from its own push records stops for a person: none is guessed.
        try:
            to = target(tenant, item)
            now = push.look(adapter, stay, to, title=spec.title, body=pull_body(spec), held=held)
        except BranchUnknown as unknown:
            return {"outcome": ENDED, "detail": {"reason": str(unknown)[:500], "route": "failure"}}
        if not now.detail.get("closed") or stay.get("cause") == LIMIT_STATUS:
            return now.reply()
        why = "pull request closed unmerged again"  # opened again once only: no third one
        try:
            if now.detail["closed"] < 2:  # closed unmerged: opened again for the next pass
                with held() as open_now:
                    if open_now:
                        ensure_pull(github, spec)
                return None
        except GitHubError as error:  # GitHub will not open one (its branch is gone, say)
            if not refused(error):
                raise
            why = str(error)
        return Observation(now.outcome or "red", {**now.detail, "finding": why}).reply()

    def waiting(stay: Payload, *, dispatched: bool = False) -> Payload | None:
        """The need owner. A wait on dependency:github-actions polls the CI provider's status;
        any other wait is preflight's. Its dispatch keeps the stay's action (a preflight that ran
        out of its limit opens or links its capability gap item there); a look carries none."""
        detail = stay.get("detail") or {}
        # Every stored credential of the stage was out: one written again since (a rotation, a
        # new one) or back ends the wait now, not at the old time (SY-DEC-031).
        if credentials is not None and worker.capacity_back(
            credentials, detail, str(stay["tenant"])
        ):
            return {"outcome": "closed", "detail": {}}
        if detail.get("need") == BASE_GREEN:  # red on the base too: green there ends it
            tenant, item = str(stay["tenant"]), str(stay["item"])
            green = base_green(github, target(tenant, item), detail)
            if not green:
                return None
            # The next checking stay is told which head waited (sy-red-on-base): a head still
            # there, not brought up to date, has no fresh check, so no fix is sent on it.
            waited = {k: detail[k] for k in ("head", "base_head") if k in detail}
            return {"outcome": "operational", "detail": {BASE_GREEN: waited}}
        if detail.get("need") != DEPENDENCY:
            if paused(str(stay["tenant"])):  # its probes are Jobs: none while drained
                return drain.held() if dispatched else None
            try:
                return preflight.wait(stay if dispatched else {**stay, "action": None})
            except drain.Drained:  # a drain started since the read: its probe Job not made
                return drain.held() if dispatched else None
        return {"outcome": "operational", "detail": {}} if ci_outage() is False else None

    def collecting(look: Look) -> Look:
        """After the item's last worker observation (its CI, its merge) collection goes on: each
        look first audits every Job still there from its containers' own results
        (`Launcher.collect_only`: an earlier Job kept while its push ran can push or report
        during CI), deleting none; the item's end deletes them once final."""

        def looked(stay: Payload) -> Payload | None:
            launcher.collect_only(str(stay["tenant"]), str(stay["item"]))
            return look(stay)

        return looked

    def manual_merge(stay: Payload) -> Payload | None:
        if stay["state"] != "merging":
            return None
        tenant, item = str(stay["tenant"]), str(stay["item"])
        head = (stay.get("detail") or {}).get("head")
        if not isinstance(head, str) or (checked := items.last_green_check(tenant, item)) is None:
            return None
        to = target(tenant, item)
        if to.unknown:  # a person's state already: no branch is guessed to look at
            return None
        return observe_external_merge(github, to, to.branch_of(item), head, checked)

    looks: dict[str, Look] = {
        # No slot is granted while drained: queued items keep their places (their usual order).
        SCHEDULER_OWNER: drain.waiting(scheduler, paused),
        NEED_OWNER: waiting,
        # A worker Job's outcome is given only once the Job has ended (JOB_ENDED): one the
        # item's table does not take for the state then ends the stay as a failure.
        EXECUTOR_OWNER: lambda stay: _ended_job(worked(stay)),
        REVIEWER_OWNER: lambda stay: _ended_job(reviewed(stay)),
        SPEC_OWNER: lambda stay: _ended_job(launcher.observe(stay)),
        DESIGNER_OWNER: lambda stay: _ended_job(launcher.observe(stay)),
        DESIGN_REVIEWER_OWNER: lambda stay: _ended_job(launcher.observe(stay)),
        # The non-code workflow's Jobs (sy-noncode-delivery-jobs): observed as design Jobs are.
        AUTHOR_OWNER: lambda stay: _ended_job(launcher.observe(stay)),
        DELIVERY_REVIEWER_OWNER: lambda stay: _ended_job(launcher.observe(stay)),
        states.COMMAND_OWNER: lambda stay: _ended_job(launcher.observe(stay)),
        CI_OWNER: collecting(
            # The limit's probe too: a pushed head with no pull request is never left there.
            lambda stay: reopened(ci, stay)
        ),
        MERGE_OWNER: collecting(lambda stay: reopened(merge, stay)),
        PERSON_OWNER: manual_merge,
    }
    owners: dict[str, Owner] = {
        SCHEDULER_OWNER: drain.waiting(scheduler, paused),
        # The planner's probes are Jobs: held while drained.
        **{name: drain.holding(owner, paused) for name, owner in preflight.owners().items()},
        CHECKER_OWNER: drain.holding(preflight.check, paused),
        # The owner's dispatch too, so a linked gap does not end the CI wait; with its action.
        NEED_OWNER: lambda stay: waiting(stay, dispatched=True),
        **launcher.owners(),
        CI_OWNER: looks[CI_OWNER],  # as its look: a closed pull request is opened again
        MERGE_OWNER: looks[MERGE_OWNER],
        PERSON_OWNER: lambda call: None,
    }

    def moving(owner: Owner) -> Owner:
        """`owner`, its call's deadline saved on the stay's run first when the stay was held by
        a drain (`drain.extend`): what the runs API shows and the observer reads is the moved
        deadline of the dispatch the owner makes."""

        def moved(call: Payload) -> Any:
            drain.extend(connect, call)
            return owner(call)

        return moved

    owners = {name: moving(owner) for name, owner in owners.items()}
    ledger = Ledger(connect)

    def bound(tenant: str, item: str, transition: Payload) -> Payload:
        """The transition with its stage run's binding and resolution (SY-DEC-028 (3))."""
        decision = transition.get("decision") or {}
        request = (decision.get("question") or {}).get("request") or {}
        granted = request and decision.get("answer") == request.get("answer")
        assert stage_run is not None
        run = stage_run(
            tenant,
            item,
            worker.MODES[str(transition["state"])],
            int(transition["dispatch"]),
            request.get("by") if granted else None,
        )
        if run is None:  # no principal of the workspace took the action: no binding
            return transition
        return {**transition, "detail": {**transition["detail"], "stage_run": dict(run)}}

    def parties(actor: Payload, run: Any) -> Payload | None:
        if not isinstance(run, Mapping) or not run.get("principal_id") or not run.get("id"):
            return None
        return {
            "actor": actor,
            "on_behalf_of": {"kind": "principal", "id": run["principal_id"]},
            "acting_identity_id": run.get("acting_identity_id"),
            "run_id": run["id"],
        }

    def acted_on(tenant: str, item: str, transition: Payload) -> Payload | None:
        """The stage run a transition of the item workflow acts on (SY-DEC-028 (4).1), and on
        whose behalf: the run of the bound stay it sends the item into (an automatic fix after
        a review's findings names the inherited fix run), else the run of the bound stay an
        outcome takes it out of; each from that run's own stored binding, never the item's
        latest actor. Its actor is the item workflow: what the worker did (its push and report)
        is recorded from the Job's own result (`worker_acts`), never read off an outcome the
        workflow took (a launcher's unrunnable is no Job's)."""
        if transition["state"] in worker.MODES:
            entered = parties(ACTOR, (transition.get("detail") or {}).get("stage_run"))
            if entered is not None:
                return entered
        left = transition.get("from_state")
        if stage_run and left in worker.MODES and transition.get("cause") == "outcome":
            with connect() as conn:
                row = conn.execute(
                    _STAY_RUN, [tenant, item, int(transition["sequence"]) - 1, left]
                ).fetchone()
            return parties(ACTOR, None if row is None else row[0])
        return None

    def left_behind(
        tenant: str, item: str, transition: Payload
    ) -> tuple[ItemSpec | None, str | None]:
        """The branch of the attempt a stay that begins another leaves, read before that stay is
        recorded; none for any other stay, a command (it keeps its branch), or an item whose
        branch is not known (never guessed)."""
        if START_OVER not in transition["detail"]:
            return None, None
        with suppress(LookupError, BranchUnknown):
            spec = items.spec(tenant, item)
            if not states.command(spec.spec):
                return spec, spec_branch(spec)
        return None, None

    def record(transition: Payload) -> None:
        tenant, item = str(transition["tenant"]), str(transition["item"])
        if (
            stage_run
            and transition["state"] in worker.MODES
            # The spec stage is no model stage of the credential precedence (SY-DEC-045): it
            # reads and answers on the review's choice, and binds no run of its own; nor do the
            # design workflow's two stages (SY-DEC-046).
            and worker.MODES[str(transition["state"])] not in worker.UNBOUND
            and transition["state_kind"] != "terminal"
        ):
            transition = bound(tenant, item, transition)
        if config.providers and transition["state"] in worker.MODES:  # the stay names its agent
            # The provider and model are shown, not relied on: a stage with no command, or a
            # cluster or database that does not answer now, records the stay without them.
            with suppress(Exception):
                job = worker.job_name(tenant, item, int(transition["dispatch"]))
                got = launcher.chosen(tenant, str(transition["state"]), job)  # the Job's own
                named = {k: got[k] for k in ("provider", "model") if k in got}
                transition = {**transition, "detail": {**transition["detail"], **named}}
        if transition["state_kind"] == "terminal" and transition.get("lifecycle") == "merged":
            # Merged: the item's end all the same, so every Job of it is collected and deleted
            # once final (`Launcher.sweep`) before the end is recorded; one kept (still
            # running, or not read) retries the step until it is collected.
            try:
                kept = launcher.collect_all(tenant, item)
            except DeleteRefused as error:  # every result collected: only the deletes are left
                label = worker.item_label(tenant, item)
                ledger.escalate(transition, {"job_cleanup_refused": str(error), "jobs": label})
                kept = []
            if kept:
                raise JobsError(f"Jobs kept until their containers' results are collected: {kept}")
        if transition["state_kind"] != "terminal" or transition.get("lifecycle") == "merged":
            person = transition["owner"] == PERSON_OWNER
            # The table says (level 9) whether this stay gives the slot back; up to level 8 a
            # person's stay did, from version 3.
            releases = transition.get("releases", person and transition.get("table_version", 1) > 2)
            left_spec, left_branch = left_behind(tenant, item, transition)

            brings = transition.get(BRINGS)

            def then(conn: psycopg.Connection[Any]) -> None:
                slot(conn, transition, releases)
                if brings is not None:  # with the stay that begins on it, or not at all
                    if amend is None:
                        raise LookupError("nothing here writes the input a restart brings")
                    amend(conn, tenant, item, transition["decision"]["question"]["request"])
                if left_spec is not None and left_branch is not None:
                    leave_attempt(conn, transition, left_spec, left_branch)

            ledger.record(transition, acted_on(tenant, item, transition), then=then)
            if person and not transition["resumed"]:  # the person owner: asked by an Event
                to = asks.resolver_of(transition["detail"])  # a pipeline fault: lane's resolver
                ledger.escalate(
                    transition,
                    {
                        **transition["detail"],
                        "person_must_answer": True,
                        **({"asked": [to], "resolver": to} if to else {}),
                    },
                )
            wait = transition["detail"] if transition["state_kind"] == "need" else {}
            if wait.get("need") == CAPACITY_NEED:  # once per lane and reset (or hour it ends)
                lane = items.spec(tenant, item).lane
                end = wait.get("reset") or str(wait.get("until"))[:13]  # the hour
                ledger.escalate(transition, {**wait, "lane": lane}, f"{lane}@{end}")
            return None
        try:
            spec = items.spec(tenant, item)
        except LookupError:  # not admitted with a spec: no branch, no Job
            return ledger.record(transition)
        with connect() as conn:  # recorded by an attempt that then stopped: the cleanup is left
            done = conn.execute(_IN_STATE, [tenant, item, transition["state"]]).fetchone()
        try:
            branch: str | None = branch_of(item, spec.admission, spec.pushed)
        except BranchUnknown:  # no branch is guessed: nothing is looked up, closed or deleted
            branch = None
        found: Any = None
        try:
            pull: Any = None
            if branch is not None:
                token = github.token(spec.repository, {"pull_requests": "read"})
                found = github.find_pull(token, spec.repository, branch)
                pull = found.number if found is not None and found.open else None
        except GitHubError as error:  # the item ends all the same; the record says why not
            found, pull = None, f"not read: {error}"
        read, merged = not isinstance(pull, str), found is not None and found.merged
        state = "open" if pull and read else "merged" if merged else "closed" if found else "none"
        state = BRANCH_UNKNOWN if branch is None else state
        left = {"repository": spec.repository, "branch": branch, "pull_request": pull}
        left |= {"pull_state": state if read else "not read", "pull_number": found and found.number}
        left["merge_sha"] = found.merge_sha if found is not None and merged else None
        detail = {**transition["detail"], "left_open": left}
        waited = clock() - datetime.fromisoformat(transition["entered_at"]).timestamp()
        if (read or waited >= UNREAD_FIRST_AFTER) and not done:  # ends while cleanup is retried
            ledger.record({**transition, "left_open": left, "detail": detail})
        gaps.settle(tenant, item)  # it waits on no capability-gap item any more
        # What each Job's worker did (a running build that pushed, say) is audited from its
        # containers' own results, and a Job deleted only once they are final (`Launcher.sweep`,
        # the one rule every deletion takes): one whose results are not collected yet (still
        # running, or not read) is kept, its token revoked, and the step is retried until it is
        # collected, past the limit too (escalated once then), whatever the item's state. Only a
        # delete the cluster refuses of Jobs all collected already (`DeleteRefused`) is escalated
        # once and no longer retried: nothing is lost. A sweep that failed otherwise (its Jobs
        # not listed, a token not revoked) has collected nothing for sure: retried, never left.
        label = worker.item_label(tenant, item)
        past = waited >= max(CLEANUP_ESCALATE_AFTER, UNREAD_FIRST_AFTER)
        try:
            kept = launcher.collect_all(tenant, item)
        except DeleteRefused as error:  # past the limit: escalated once, then no longer retried
            if not past:
                raise
            return ledger.escalate(transition, {"job_cleanup_refused": str(error), "jobs": label})
        except JobsError as error:  # not collected: retried until it is, escalated once past it
            if past:
                ledger.escalate(transition, {"job_collection_pending": str(error), "jobs": label})
            raise
        if kept:
            pending = f"Jobs kept until their containers' results are collected: {kept}"
            if past:
                ledger.escalate(transition, {"job_collection_pending": pending, "jobs": label})
            raise JobsError(pending)
        if not done:  # last when GitHub was not read, so that a retried step stores its read
            ledger.record({**transition, "left_open": left, "detail": detail})

    def current(look: Look) -> Look:
        def guarded(stay: Payload) -> Payload | None:
            with connect() as conn:
                found = conn.execute(_IN_STATE, [stay[key] for key in ("tenant", "item", "state")])
            return look(stay) if found.fetchone() else None

        return guarded

    deployment_policy = policy or policies.shipped()

    def pinned_policy(tenant: str, item: str) -> Any:
        """The rules the item pinned at admission (SY-DEC-040), or None for an item admitted
        before items pinned them. The step has one attempt, so a read that fails is tried
        again here; a database not yet migrated to the pin (an upgrade's kernel can start
        before its migration) holds no pinned item, so it is read as none."""
        for attempt in range(3):
            try:
                with connect() as conn:
                    row = conn.execute(
                        "SELECT decision_policy FROM sortyard.item_spec"
                        " WHERE workspace_id = %s AND item_id = %s",
                        (tenant, item),
                    ).fetchone()
                return row[0] if row is not None else None
            except psycopg.errors.UndefinedColumn:
                return None
            except psycopg.OperationalError:
                if attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))
        return None

    def decide(question: Payload) -> Payload | None:
        # The policy the item pinned, else (an item admitted before pins) the deployment's.
        # Read by this step, not the workflow, so the workflow is unchanged.
        said = question.get("detail")
        if isinstance(said, Mapping) and said.get("rule") == FIX_DIFF_RULE:
            # Rule fix-diff-review: what the review of a fix's diff holds goes to a person,
            # whatever a table's default or a policy says (never resume: another review).
            return {"answer": "escalate", "reverse": FIX_DIFF_REVERSE}
        pinned = pinned_policy(str(question["tenant"]), str(question["item"]))
        chosen = policies.from_record(pinned) if pinned else deployment_policy
        reply = chosen.decide(question)
        # A person's answer (D3) carries what the item goes on with: the head, the findings it
        # closes, a person's words for the fix. Only a table with those answers takes them.
        if reply is None:
            return None
        extra = policies.detail(question, reply["answer"])
        return reply if extra is None else {**reply, "detail": extra}

    looks = {owner: current(look) for owner, look in looks.items()}
    collector = (
        None
        if mask is None
        else LogCollector(
            jobs=log_jobs or jobs,
            logs=JobLogs(connect),
            stays=items.open_stays,
            mask=mask,
            audit=launcher.audit_ended,
        )
    )
    exporter = None if tracer is None and meter is None else TraceExporter(tracer, connect, meter)

    def full_log(tenant: str, item: str, dispatch: int, job: str) -> list[tuple[str, str]] | None:
        """A dispatch's log lines (container, text), for a review's whole result: the kept log,
        brought up to the Job's end first; without a collector (no mask), the Job's pod log."""
        if collector is not None:
            JobLogs(connect).open(tenant, item, dispatch)  # as a collector pass opens it
            collector.collect(tenant, item, dispatch, stay_open=True)
            lines: list[tuple[str, str]] = []
            after = 0
            with connect() as conn:
                while page := read_log(conn, tenant, item, dispatch, after).lines:
                    lines += [(str(line["container"]), str(line["text"])) for line in page]
                    after = int(page[-1]["seq"])
            return lines
        read = (log_jobs or jobs).logs(job, {}, READ_CAP)
        if read is None:
            return None
        # A pod log line is led by its RFC 3339 time and a space.
        return [
            (step, line.split(" ", 1)[1] if " " in line else line)
            for step, text in read.items()
            for line in text.splitlines()
        ]

    def whole_result(tenant: str, item: str, dispatch: int, job: str, digest: str) -> str | None:
        """A Job's whole result by the digest its termination message names, kept apart from
        its log before the cap (sy-whole-result-kept-apart), verified; None: none matches. The
        kept one is read first (a pod log that cannot be read never hides it). Without a
        collector (no mask) no log is kept: the line read from the Job's pod log."""
        if collector is None:
            lines = full_log(tenant, item, dispatch, job)
            if lines is None:
                raise LookupError("the Job's log could not be read")
            said = full_bodies(lines)
            return next((b for b in said if hashlib.sha256(b.encode()).hexdigest() == digest), None)
        return kept_whole_result(connect, collector, tenant, item, dispatch, job, digest)

    def log_drained(
        tenant: str, item: str, dispatch: int | None, job: str, status: Any = None
    ) -> bool:
        """Whether every pod of the Job that `status` read and collected (each final) had its
        log read to its end into the kept log, read now, whatever a cached marker says (a
        collector pass may be between passes, or have marked it before a last line): what a
        sweep asks before letting a Job's pods go (R4). Without a collector no log is kept,
        and none is lost by a delete."""
        if collector is None:
            return True
        if dispatch is None or status is None:
            return False  # its log cannot be found: kept, never deleted with its lines
        return collector.final_read(tenant, item, dispatch, job, status)

    def log_collected(tenant: str, item: str, dispatch: int, job: str) -> bool:
        """Whether the dispatch's kept log is positive evidence that an earlier kernel collected
        the Job `job` whole already (ended complete, this Job drained: `JobLogs.collected`): the
        one proof on which R4's rule deletes a Job a current kernel reads as never-final because
        it was made before its pods were held until collected (no `COLLECT_FINALIZER`) and its
        pod was garbage-collected. Without a collector (or before 0026) there is no kept log, so
        no such Job can arise and none is proven collected: it is kept, never deleted."""
        if collector is None:
            return False
        return JobLogs(connect).collected(tenant, item, dispatch, job)

    def job_state(tenant: str, item: str, name: str) -> str | None:
        """A Job of the item as a drain's look reads it: active (not ended), collecting (ended,
        and its outcome not taken yet, or not yet audited and its log read to its end by the
        collector), or None (done, gone). It reads only: it collects nothing."""
        status = jobs.status(name)
        if status is None:
            return None
        if status.phase == RUNNING:
            return "active"
        labels = (jobs.get(name) or {}).get("metadata", {}).get("labels") or {}
        number = str(labels.get(DISPATCH_LABEL, ""))
        dispatch = int(number) if number.isdigit() else None
        if dispatch is not None and items.stay_open(tenant, item, dispatch):
            return "collecting"
        # Collected only on the evidence the collector (or a sweep) writes once the Job's final
        # push, report and use were audited and its log read to its end (`drained` on its kept
        # log): read, never written, here, so this look takes no part in collection (R4).
        if collector is not None and (
            dispatch is None or name not in JobLogs(connect).state(tenant, item, dispatch).drained
        ):
            return "collecting"
        return None

    watch = drain.Watch(
        connect,
        lambda tenant, item: jobs.earlier(worker.item_label(tenant, item), 2**31),
        job_state,
    )
    closer = PullCloser(github, connect, mask)  # the reason published through the redaction
    return Runtime(
        owners,
        looks,
        decide,
        record,
        items,
        gaps,
        table,
        collector,
        exporter,
        closer,
        watch,
        scheduler.sweep,
        repository.commit_of,
    )


def kept_whole_result(
    connect: Callable[[], Any],
    collector: LogCollector,
    tenant: str,
    item: str,
    dispatch: int,
    job: str,
    digest: str,
) -> str | None:
    """A Job's whole result by the digest `digest` its termination message names, verified:
    the one kept apart from its log (`LogCollector.whole_result`, read from the Job's pods when
    none is kept yet); when no kept record matches that digest, whatever other pods of the Job
    kept (the pod that named it may be gone from the listing, or the Job was collected before
    0056), the full-result line whose digest it is that the dispatch's kept log holds, once
    brought up to what the Job's live pods print now (as `full_log` does). None: none matches
    (a person decides, R9); a failure to read the pods stands only when none does."""
    failed: Exception | None = None
    try:  # the kept one first, then read from the Job's pods when none is kept yet
        kept = collector.whole_result(tenant, item, dispatch, job, digest)
    except Exception as error:  # its pods could not be read now
        kept, failed = None, error
    if kept is not None:
        return kept
    # Read the store again: a pod's verified result may have been kept before a sibling
    # pod's read failed; that one is the result, whatever the failure.
    body = JobLogs(connect).result(tenant, item, dispatch, job, digest)[1]
    if body is not None:
        return body
    # None kept: the kept log is brought up to what the Job's live pods print now, as before
    # (a pod not yet final, a container's status still missing, is read too, and a whole
    # result that read sees is kept apart by the digest its pod names), before anything is
    # found missing: the background collector may not have read the Job yet (R9).
    try:
        JobLogs(connect).open(tenant, item, dispatch)  # as a collector pass opens it
        collector.collect(tenant, item, dispatch, stay_open=True)
    except Exception as error:  # its pods could not be read now
        failed = failed or error
    body = JobLogs(connect).result(tenant, item, dispatch, job, digest)[1]
    if body is not None:
        return body
    # A pod of the Job that named this digest was read printing no line that matches it: its
    # answer stands (a person decides, R9). The dispatch's kept log says no pod, so a line
    # another pod printed never makes it good.
    if JobLogs(connect).unavailable(tenant, item, dispatch, job, digest):
        return None
    # No record kept apart matches the digest asked for (whatever other pods kept: the pod
    # that named it may have gone, or the Job was collected before 0056): its full-result
    # line, kept in the dispatch's log as before, is read from there, verified by the same
    # digest.
    bodies: list[str] = []
    after = 0
    with connect() as conn:
        while page := read_log(conn, tenant, item, dispatch, after).lines:
            bodies += full_bodies((str(line["container"]), str(line["text"])) for line in page)
            after = int(page[-1]["seq"])
    found = next((b for b in bodies if hashlib.sha256(b.encode()).hexdigest() == digest), None)
    if found is None and failed is not None:
        raise failed
    return found
