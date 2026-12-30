"""The generic item workflow: one function that runs any state table (HARNESS-V3 section 3.1).

For each state the item enters, the workflow records the transition, calls the state's owner
step, starts the state's limit as a durable timer, and takes whichever comes first: the owner's
outcome (looked up in the state's `next`) or the limit, in which case the state's declared
default is applied and recorded. A decision state asks the decision step once and always leaves
with an answer in the same pass: the policy's, else the item's own default, else the table's,
recorded with the question and how to reverse it.

Behaviour lives in three steps the worker supplies (`register`): the owners that do the work,
the decision service, and the recorder that persists each transition. The workflow itself is
replayed from history, so it holds no I/O and reads no clock but the engine's.

An owner replies in one of two ways. It returns an outcome at once, or it returns none and the
outcome arrives later as an input signal (`send_outcome`), which is how a webhook reports that
a build, a check or a review finished. Either way the limit covers the whole stay.

Nothing an owner, the decision service or a signal sends can stop the workflow: a reply that is
not understood counts as no reply, and the limit and its default still apply. These rules keep
an item from spinning between rounds with no timer, or churning between rounds for ever:

- An outcome the state does not know is not acted on at once. The item stays until the limit
  passes, then takes the default. So an owner that keeps answering nonsense is dispatched once
  per limit, not in a loop.
- A decision that repeats (the same question, straight after it got the same answer) does not
  give that answer again. It gives the table's `on-repeat` answer, which leads to a wait on a
  named need: "a different answer". That is a stop on evidence of repetition, not on a count.
- The table's own answer is given to a question (state, cause, outcome, action) once in the
  item's life, and never to a question of the round budget (a repeat-finding limit's `rounds`,
  counted since a person last decided, up to table version 6), to a fixer's `stuck` (from
  version 7, where nothing counts rounds: SY-DEC-034) or to one from the wait on a different
  answer: those get the `on-repeat` answer too, which in the shipped table is a person's
  (SY-V3-CHURN-BOUNDED).
- From version 8 a round that changed nothing is evidence of no progress (I102, SY-DEC-034,
  amended 2026-12-05): an outcome that would send the item to fixing or reviewing on a head
  (and, for a fix, with a finding) it went there with since its last decision, or to a fix on
  a head a fix left unchanged, sends it to the decision instead, with the cause `no-progress`
  and the reason. A head that is only merges of the base on top of such a head (a branch
  update: the CI adapter's red names the heads it was made from, `base_merged_from`, by the
  rule of `MergeAdapter._reviewed`) counts as that head; an unrelated-failure answer the
  worker says it pushed a commit beside (`pushed`) leaves no head unchanged
  (sy-unrelated-failure-base-merge-progress).
  That is always escalated, whatever answers it: a person is asked. Nothing is
  counted; the same work on the same head is not done twice. A recheck request is not new work
  either (sy-recheck-needs-new-input): when the check it asks for fails on the head the last
  failed check was on, whatever check fails, the item goes to that same decision (cause
  `no-progress`, always a person's) with a reason naming no new head, never to a fix of the old
  failure; a recheck on a new head, or one whose check passes, goes on as before. Only a request
  marked `needs_new_head` (sent so from this change on) is held to it, so an item whose recheck
  was recorded before replays as it ran.
- On a table of version 3 a person's stay (owner `person`) gives the item's lane slot back (the
  record step does), so an answer that sends the item back to work goes to the queue first and
  on to that work once the scheduler dispatches it again (SY-V3-ESCALATION-FREES-SLOT).

From rules level 9 (SY-DEC-040, amended 2026-12-06) each rule below that the code held by table
version is a key of the table, read through `Rules` (`rules_of`): which state is the review and
which finding kinds block its verify round, which owner is probed at its limit, which call
carries the rounds, which states a round of no progress stops, which stays give the slot back,
and which questions the table never answers itself. Up to level 8 `rules_of` returns the rules as
the code held them, so an item replays on exactly what it ran on.

Nothing outside the workflow changes an item's state. A person or an agent who wants a change
sends a request (`send_request`); the workflow takes the item to its decision state with the
request as the question, and the decision service answers it like any other decision. A request
does not cost the item its place: when the answer is to carry on, the stay it interrupted
resumes with the same dispatch and the same deadline, and outcomes that arrived meanwhile are
kept. A request is applied once, however many times it is delivered.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sortyard.engine import Context, Engine, LimitPassed, Registry, StepFailed, WorkflowNotFound
from sortyard.kernel import drain, states
from sortyard.kernel import policy as policies
from sortyard.kernel.states import (
    ASKED,
    DIRECT,
    FIX,
    FIX_MODE_STATES,
    NOT_CLOSER,
    ORIGIN,
    PLANNER_OWNER,
    RESTART,
    RULES_IN_TABLE,
    UNAGREED,
    Default,
    State,
    StateTable,
    from_record,
    parse_duration,
    planned_queue,
    request_decision,
    shipped,
    to_record,
)
from sortyard.kernel.trace_ids import clean_stats

ITEM_WORKFLOW = "sortyard.item"
OWNER_STEP = "sortyard.item.owner"
DECIDE_STEP = "sortyard.item.decide"
RECORD_STEP = "sortyard.item.record"
INPUT_SIGNAL = "sortyard.item.input"

# What a step may take for one attempt. An owner step dispatches work and returns; work that
# takes long reports back through `send_outcome`, inside the state's limit.
STEP_TIMEOUT = timedelta(seconds=60)

Payload = Mapping[str, Any]
Owner = Callable[[Payload], Payload | None]
Decide = Callable[[Payload], Payload | None]
Record = Callable[[Payload], None]


def workflow_id(tenant: str, item: str) -> str:
    """The workflow id of one item of one tenant.

    The tenant's length leads it: a tenant id and an item id may both contain every character
    an id allows, so no separator alone could keep `a:b` + `c` apart from `a` + `b:c`.
    """
    return f"item:{len(tenant)}:{tenant}:{item}"


def register(
    registry: Registry,
    *,
    owners: Mapping[str, Owner],
    decide: Decide,
    record: Record,
    table: StateTable | None = None,
) -> None:
    """Put the item workflow and its three steps on a worker's registry.

    `owners` maps an owner name from the state table to the function that does that owner's
    work. It gets the call (item, tenant, state, owner, dispatch, attempt, cause, action,
    detail, limit_seconds: what is left of the stay's limit) and returns `{"outcome": ...,
    "detail": {...}}`, or nothing when the outcome will arrive as an input. `decide` gets the
    question and returns `{"answer": ..., "reverse": ...}` or nothing. `record` gets every
    transition event and must persist it; the item does not move on until it has. It may be
    called more than once for a transition; the item and the event's sequence identify it.

    Every owner `table` names (the shipped table unless given) must be in `owners`: a worker
    that cannot do a state's work is refused here, not found out by an item waiting in it.
    """
    table = table or shipped()
    missing = sorted(
        {state.owner for state in table.states.values() if state.owner and not state.decision}
        - set(owners)
    )
    if missing:
        raise ValueError(f"no owner registered for {missing}")

    def owner_step(call: Payload) -> Payload | None:
        owner = owners.get(call["owner"])
        if owner is None:
            raise LookupError(f"no owner {call['owner']!r} is registered on this worker")
        return owner(call)

    # Owners and the recorder are retried until they succeed; the state's limit bounds an
    # owner. The decision step gets one attempt: a decision answers in the pass that asks.
    registry.step(OWNER_STEP, timeout=STEP_TIMEOUT)(owner_step)
    registry.step(RECORD_STEP, timeout=STEP_TIMEOUT)(record)
    registry.step(DECIDE_STEP, timeout=STEP_TIMEOUT, max_attempts=1)(decide)
    registry.workflow(ITEM_WORKFLOW)(item_workflow)


def _is_answer(candidate: Any, state: State) -> bool:
    """A decision answer counts only if it names one of the state's answers and says how to
    reverse it."""
    if not isinstance(candidate, Mapping):
        return False
    answer, reverse = candidate.get("answer"), candidate.get("reverse")
    named = isinstance(answer, str) and answer in state.next
    return named and isinstance(reverse, str) and bool(reverse.strip())


async def start_item(
    engine: Engine,
    item: str,
    *,
    tenant: str,
    risk_tier: str = "medium",
    table: StateTable | None = None,
    decision_default: Payload | None = None,
    merge_gate: bool | None = None,
) -> str:
    """Start the workflow of one item and return its workflow id.

    The item runs on `table` (the shipped one unless given) for its whole life, as checked
    now. `decision_default` is the item's own answer for decisions policy does not cover:
    `{"answer": ..., "reverse": ...}`; one that no decision state of the table could give is
    refused here. `merge_gate` starts it with the merge gate's routes (MERGE_GATE); unless
    given, as the installation says (`merge_gate_routes`).
    """
    table = table or shipped()
    for state in table.states.values():
        if state.limit and state.limit.by_tier and risk_tier not in state.limit.by_tier:
            raise ValueError(f"state {state.name!r} has no limit for risk tier {risk_tier!r}")
    if decision_default is not None and not any(
        _is_answer(decision_default, state) for state in table.states.values() if state.decision
    ):
        raise ValueError("decision_default must name an answer of the table and how to reverse it")
    identifier = workflow_id(tenant, item)
    routed = merge_gate_routes() if merge_gate is None else merge_gate
    await engine.start(
        ITEM_WORKFLOW,
        identifier,
        {
            "item": item,
            "tenant": tenant,
            "risk_tier": risk_tier,
            "table": to_record(table),
            "decision_default": dict(decision_default) if decision_default else None,
            **({MERGE_GATE: True} if routed else {}),
            BUILT_RESETS: True,
            MERGE_QUEUE: True,
        },
    )
    return identifier


async def started_run(engine: Engine, item: str, *, tenant: str) -> Mapping[str, Any] | None:
    """The start the engine kept for an item's workflow, whoever sent it: `{"table": <its state
    table's record>, "markers": {MERGE_GATE: bool}}`, or None when no workflow of the item was
    started. An admission that recovers an ambiguous start reconciles with this, never with
    what it would start now (sy-admission-first-start-recovery)."""
    try:
        arg = await engine.started_with(workflow_id(tenant, item))
    except WorkflowNotFound:
        return None
    if not isinstance(arg, Mapping) or not isinstance(arg.get("table"), Mapping):
        raise ValueError(f"the workflow of {item!r} was started without a state table")
    return {"table": dict(arg["table"]), "markers": {MERGE_GATE: bool(arg.get(MERGE_GATE))}}


async def send_outcome(
    engine: Engine,
    identifier: str,
    *,
    state: str,
    outcome: str,
    detail: Payload | None = None,
    dispatch: int | None = None,
    job_ended: bool = False,
    stats: Mapping[str, int] | None = None,
) -> None:
    """Report an owner's outcome for the state the item is in. `job_ended`: it was read from a
    worker Job that has ended, so one the state does not take ends the stay (JOB_ENDED).
    `stats`: what that Job's result said of its run, kept on the stay it ends (JOB_STATS).

    An outcome for another state is ignored, and so is one that arrived before the item
    entered the state. Pass the `dispatch` number the owner was called with to have a late
    report from an earlier stay in the same state ignored too.
    """
    await engine.signal(
        identifier,
        INPUT_SIGNAL,
        {
            "kind": "outcome",
            "state": state,
            "dispatch": dispatch,
            "outcome": outcome,
            "detail": dict(detail or {}),
            **({JOB_ENDED: True} if job_ended else {}),
            **({JOB_STATS: dict(stats)} if stats else {}),
        },
    )


async def send_request(
    engine: Engine, identifier: str, *, request_id: str, answer: str, reason: str, by: Payload
) -> None:
    """Ask the item's workflow for a change: that its next decision be `answer`.

    The request is a question, not a write. The workflow takes the item to its decision state
    and the decision service answers; the request, the answer and its source are recorded.
    """
    await engine.signal(
        identifier,
        INPUT_SIGNAL,
        {
            "kind": "request",
            "request": {
                "id": request_id,
                "answer": answer,
                "reason": reason,
                "by": dict(by),
                # A recheck is held to a new head (sy-recheck-needs-new-input).
                **({NEW_HEAD: True} if answer == RECHECK else {}),
            },
        },
    )


def _request(received: Any) -> dict[str, Any] | None:
    """The request an input carries, if it is one the workflow can read."""
    if not isinstance(received, Mapping) or received.get("kind") != "request":
        return None
    request = received.get("request")
    if not isinstance(request, Mapping) or not isinstance(request.get("answer"), str):
        return None
    return dict(request)


def _apply_default(state: State, default: Default, retries_used: dict[str, int]) -> str:
    """The state the declared default sends the item to; counts the retries it spends."""
    used = retries_used.pop(state.name, 0)
    if default.kind == "retry" and used < default.retries:
        retries_used[state.name] = used + 1
        return state.name
    return default.to or state.name  # redispatch names no state: it stays


def _limit_for(state: State, tier: str, detail: Payload, now: datetime) -> timedelta | None:
    """The time the item may stay in `state`: none for a queue, a decision and an end."""
    limit = state.limit
    if limit is None or state.terminal or state.decision:
        return None
    if limit.by_tier:  # by risk tier, and the time bound of repeat-finding
        return limit.by_tier.get(tier) or min(limit.by_tier.values())
    if limit.kind == "by-need":
        with suppress(TypeError, ValueError):  # the need's end (`until`, with its offset:
            if isinstance(until := detail.get("until"), str):  # SY-DEC-017), else the duration
                return max(datetime.fromisoformat(until) - now, timedelta(0))
            return parse_duration(str(detail.get("limit")))  # it sets; else the limit's own
    return limit.duration


def _outcome(reply: Any) -> tuple[str, dict[str, Any]] | None:
    """The outcome and detail of an owner's reply or an outcome input, if it carries one."""
    if not isinstance(reply, Mapping) or not isinstance(reply.get("outcome"), str):
        return None
    detail = reply.get("detail")
    return reply["outcome"], dict(detail) if isinstance(detail, Mapping) else {}


def _verified(
    recorded: list[Any], detail: Payload, kinds: tuple[str, ...] = ("security", "data-loss")
) -> tuple[tuple[str, Any], Any]:
    """A verify round's outcome, judged here (SY-DEC-024): approved only when `fixed` has a "1"
    for each recorded finding, in their order, and no `new` finding is security or data loss;
    such a one blocks and joins `recorded`. Other new ones are noticed, not blocking."""
    fixed, new = str(detail.get("fixed") or ""), list(detail.get("new") or [])
    # The worker's overflow slot (findings that block, left out for room) blocks whatever kind
    # it is marked: a worker that packs by other kinds than the table's still marks one.
    over = int(detail.get("dropped") or 0) > 0
    blocking = [
        found
        for found in new
        if found.get("kind") in kinds or (over and found.get("key") == OVERFLOW_KEY)
    ]
    keys, named = {f["key"] for f in recorded}, {f["key"] for f in blocking}
    fresh = [found for found in blocking if found["key"] not in keys]
    unfixed = [f for n, f in enumerate(recorded) if fixed[n : n + 1] != "1" or f["key"] in named]
    recorded += fresh  # a new one leads below, so the repeat-finding limit sees it first
    kept = {"head": detail.get("head"), "dropped": detail.get("dropped", 0)}
    notes = {**detail, "noticed": [found for found in new if found not in blocking]}
    if blocks := fresh + unfixed:
        return ("findings", {**kept, "finding": blocks[0]["key"], "findings": blocks}), notes
    return ("approved", kept), notes


CHECKING, REVIEWING = "checking", "reviewing"
EXECUTOR = "executor"
OVERFLOW_KEY = "more-blocking-findings"  # the worker's slot for blocking findings left out
# The proof a review's findings report is whole (sy-fix-diff-hold-auto-direct, R9), which only
# the lane's reading of a Job's result sets (sortyard.lane.worker.outcome_of and its read of the
# kept log), never copied from what the Job wrote: read back whole from the kept log by its digest,
# or reported with an explicit count of 0 left out by a worker that counts them. A report with
# neither (a worker before the count trimmed texts and kept every key) proves nothing, and the
# table never answers direct on it.
WHOLE, WHOLE_BY_DIGEST, WHOLE_BY_COUNT = "whole", "digest", "count"
OUTPUT_UNAVAILABLE = "output-unavailable"  # a red head whose failed checks' output was not read
RED_ON_BASE = "red-on-base"  # a red head whose failed checks are red on the base head too (C3)
# The head to merge is not the commit the item's last review saw, nor that commit with only merges
# of the base on top (trust T2): the commits since go to a review of their own diff.
UNREVIEWED = "unreviewed"
# A review of a fix's diff that finds the fix left an earlier finding unanswered (rule
# fix-diff-review): a person decides; never a second fix round.
UNANSWERED_AFTER_FIX = "unanswered-after-fix"
# sy-review-before-ci: on a table whose build goes to its review first (building.built is a review
# state), the build's stay says its pull request waits (opening it starts CI), and a review stay
# whose approval goes to a check stay says its approval opens it. CI then first runs on a head a
# review approved. A table that checks first (the shipped one) sends neither and runs as before.
PULL_AT_APPROVAL = "pull_at_approval"
# A review Codex refused to do (sy-review-refusal-outcome): no verdict, no findings.
REFUSED = "refused"
MERGE_OWNER = "merge-adapter"  # the owner of a merging state (sortyard.lane.github)
REVIEWER_OWNER = "reviewer"  # the owner of a state a review Job runs in
# The merge gate (sy-refusal-after-findings-waive; R9): a merge stay is entered only with a
# candidate head that a completed change review of this item approved, exactly; the stay's
# detail names it (`APPROVED`), the merge adapter's sole merge authorization. A head no review
# gave a verdict on goes to a review first; any other (findings on it, a refusal only after
# them, no head at all) is put to a person (`UNAPPROVED`), whatever a policy would answer.
APPROVED = "approved_head"
UNAPPROVED = "unapproved-head"
# Marks a workflow started with the merge gate's routes (`start_item`): only such a workflow is
# sent to a review or a person by the gate, or by a granted recheck on the held head to the
# no-progress decision, so a history from before them replays as it ran; any level 9 merge stay
# names its approved head (None: none), which the merge adapter requires.
MERGE_GATE = "merge_gate"
# The installation turns the gate's routes on (chart `mergeGate.routes`): until then no item is
# started with MERGE_GATE. A routed item's history (a fix's head sent from its checks straight
# to a review, a head with findings put to a person) is one a kernel from before the gate
# (5496dcb8) cannot replay, so the routes are turned on only once the release an automatic
# rollback would go back to has the gate too (estate-gitops#449 review). Without them a level 9
# item records the history that kernel records, and the merge adapter still merges only the
# head a review approved (tests/test_merge_gate_rollback.py).
MERGE_GATE_ENV = "SORTYARD_MERGE_GATE_ROUTES"
# Marks a workflow whose built outcomes reset its review record (sy-review-before-ci): a head
# built again after a review (a missing-dependency wait through planning, a rebuild) is reviewed
# whole (FULL_REVIEW: the change against the base, no baseline of an earlier verdict), never for
# its diff since that verdict nor as a verify round of the earlier review's findings. On a table
# whose build goes to its review first (building.built = reviewing) that review would otherwise
# be a verify round, told of a CI run that never ran. An item started before the mark replays as
# it ran.
BUILT_RESETS = "built_resets_review"
# Marks a workflow that runs the merge queue's steps (sy-merge-queue-v3): the kernel's own
# versioning, as MERGE_GATE and BUILT_RESETS are. Only a workflow started with it sends a merging
# stay the mark (so the merge adapter may answer QUEUED_OUTCOME), notes that answer, and asks the
# merge adapter at the merging limit; and it asks only in a stay the adapter said it enqueued
# (the repository requires a queue). A repository without a queue sees no new step, signal or
# answer: its history is the one the kernel before it records, and replays there.
MERGE_QUEUE = "merge_queue"
# The merge adapter's answer once it enqueued the stay's head (sy-merge-queue-v3): not a move,
# only a note that this stay's repository requires a queue. A workflow without MERGE_QUEUE is
# never sent it (its stays carry no mark), and one would pass it over as an unknown outcome.
QUEUED_OUTCOME = "queued"
# How many merging limits in a row a queued stay's probe may go unread (failed, timed out, no
# answer) before the stay is a person's (no-progress): never the limit's merge retry.
QUEUE_UNREAD = 3


# On the detail of the stays that begin an attempt (SY-DEC-049): its number, from 2. The attempt's
# branch is named for it, and the item's reads of its reviews (sortyard.kernel.store) begin there.
# Only a table with `attempt-over` has it; an item on any other replays unchanged.
START_OVER = "start_over"
# On a review stay's detail: a fix ended since the last review (`_Attempt.fixed`), so a head that is
# still the reviewed one is one the fix left as it was (the reviewer's brief says so).
FIX_ENDED = "fix_ended"
# How a fix ends with an answer per finding, or a commit.
FIX_ANSWERED = ("fixed", "replied", "unresolved")
# On the run of a plain retry of a review after a fix (sy-plain-retry-fresh-review), which was never
# asked what the fix left open: the blocking findings it raised. They are no count of what is open;
# the normal review that follows is handed them beside the earlier ones (SY-DEC-049).
RAISED = "raised"
# The new spec or outcome a person's restart brings, on its request and on the one transition that
# begins the attempt: the record step writes it as the item's next input version with that stay, so
# a request the workflow does not take changes nothing.
BRINGS = "brings"


def merge_gate_routes() -> bool:
    """Whether this installation starts items with the merge gate's routes (MERGE_GATE_ENV)."""
    return os.environ.get(MERGE_GATE_ENV, "").strip().lower() == "true"


# A review that held its head for a person (rule fix-diff-review, or a result not read whole):
# the head's effective verdict is then this, never an approval, until a fresh approval or a
# checked waiver of the hold the decision policy granted (R9).
HELD_VERDICT = "held"


def merge_bound(version: object, merges: Iterable[object]) -> bool:
    """Whether a table's merge is bound to the head the last review gave its verdict on: rules
    level 9 on (a stay is sent its outcomes) and the `next` of every merge-adapter state takes
    `unreviewed` (T2); a table with none merges by a person alone. `merges` are those states'
    `next` maps. Anything else is the legacy merge path, where the merge adapter reads the
    stay's own head as the reviewed one."""
    return (
        isinstance(version, int)
        and not isinstance(version, bool)
        and version > 8
        and all(isinstance(n, Mapping) and UNREVIEWED in n for n in merges)
    )


def refusal_routed(table: StateTable, name: str) -> bool:
    """Whether a refused review on state `name` of `table` is an outcome the table routes
    (sy-review-refusal-outcome; R9): the state declares `refused` and the table's merge is bound
    to the reviewed head (`merge_bound`). Otherwise a refusal ends the stay as a failed review
    did before: no refused outcome, so no route or policy answer for one is ever reached."""
    state = table.states.get(name)
    merges = (s.next for s in table.states.values() if s.owner == MERGE_OWNER)
    return state is not None and REFUSED in state.next and merge_bound(table.version, merges)


FIX_DIFF_RULE = policies.FIX_DIFF_RULE  # the rule's name a held review's detail carries
SCOPE_GROWTH_RULE = policies.SCOPE_GROWTH_RULE  # an approval held on unaccepted scope growth
#: On the stay a person's closing answer at a scope-growth stop sends the item to: the head whose
#: growth it accepted. The growth every fix round reported up to that stay is accepted
#: (`Items.last_scope_growth` counts only the rounds after it).
SCOPE_ACCEPTED = "scope_accepted"
# A review whose whole result (every finding) could not be read back from the Job's kept log
# (the lead, 12-08 10:52 AM ET): a person decides; it never merges on part of the list.
RESULT_UNREADABLE = "result-unreadable"
# The outcomes of a review that holds its head for a person, never an approval of it (R9).
HELD = (UNANSWERED_AFTER_FIX, RESULT_UNREADABLE)
UNRELATED = "unrelated-failure"  # a fixer's answer: the failing check is not this change's (C3)
# The raw logs a stay or a decision carries beside a red stay's own `output` (sy-ci-logs-withheld):
# the failed checks' output an unrelated-failure decision carries, the fixer's answer it carries,
# and the base's output a red-on-base wait records. Each is stored nested under an `output` key
# (`{"check_log": {"output": ...}}`), which every release's listItemRuns filter withholds at any
# depth, so a rollback to an earlier release (to fee0fc9, the floor) serves none of it. Records
# 358f800 wrote hold them flat under the older keys, which `log_of` reads as well.
CHECK_LOG, FIXER_LOG, BASE_LOG = "check_log", "fixer_log", "base_log"
FLAT_LOGS = {CHECK_LOG: "check_output", FIXER_LOG: "fixer_output", BASE_LOG: "base_output"}


def logged(output: Any) -> dict[str, Any]:
    """A raw log as a detail stores it: under an `output` key (sy-ci-logs-withheld)."""
    return {"output": output}


def log_of(detail: Any, key: str) -> Any:
    """The raw log `detail` holds under `key` (`CHECK_LOG`, `FIXER_LOG`, `BASE_LOG`), nested as
    `logged` writes it or flat under the key 358f800 wrote; None when it holds none."""
    if not isinstance(detail, Mapping):
        return None
    held = detail.get(key)
    if isinstance(held, Mapping) and "output" in held:
        return held["output"]
    return detail.get(FLAT_LOGS[key])


LIMIT_STATUS = "limit-status"  # the cause of the owner call made at a checking limit
RUNNING = "running"  # its answer when a run is in progress: not late (a `running` table)
VERDICTS, BLOCKING = ("approved", "findings"), ("security", "data-loss")
REQUESTED = "@request"
# An owner's report that its work ended with no outcome the state can use (a worker Job that
# ended, failed or with a result that could not be read): the stay ends now, and the table's
# default (a retry, then the decision) applies at once instead of after the whole limit. Only
# an observer that knows the work has ended sends it; a history without one
# replays unchanged.
ENDED = "@ended"
# The key the reason an @ended reply gave is kept under: on the move out of the stay it ended,
# and on the detail of the stay entered next (its run, a decision's question).
ENDED_REASON = "ended"
# Set on an outcome input read from a Job that has ended: one the state does not take
# then ends the stay as ENDED (route failure) instead of being passed over until the limit.
JOB_ENDED = "job_ended"
# The key of a worker Job's cleaned stats (`trace_ids.clean_stats`): beside the outcome on its
# reply and its input, never in the outcome's detail (which the next stay is handed), and on the
# record of the stay the outcome ended. Only a Job's result with stats brings it, and it changes
# no step the workflow schedules, so a history without it replays unchanged.
JOB_STATS = "stats"
FAILED_ROUTE = 1 << 30  # retries counted as spent: the default goes on to its `then`
# A need the lane file does not declare (G3): the planning stage's outcome that asks a person.
UNKNOWN_NEED = "unknown-need"
# The answers to it by which the item goes on without the need: the planning stage is told so.
SETTLING = ("proceed", "re-scope")
# The answer to it by which a person asks for a lane-file change: the planning stage is told
# the ids of the gap items that answer's wait opened or joined, so it waits on those while they
# are open, and on no other gap item (a probe's or a build's, of the same need too).
ADDING = "add-to-set"
NEED = "a-different-answer"  # the need a repeated or escalated decision waits on
RECHECK = "recheck"  # a request for the checks again: new work only on a new head
NEW_HEAD = "needs_new_head"  # marks a recheck request held to that (an older one is not)
# Marks a checked closing request of a held fix-diff review that the decision policy granted the
# sender's role, whatever the role (I156): its waiver approves the held head as an admin's does.
# A request recorded before the mark replays as it ran (an admin's alone approved the head).
GRANTED_HELD = "granted_held"
CI_OWNER, NEED_OWNER = "ci-adapter", "need"  # the owners of a check stay and of a wait
# The rounds a fix's call remembers (SY-DEC-034): the outcomes of building and fixing that end a
# round, how many rounds are kept, and the characters kept of the finding and output after one.
ROUNDS, KEPT, SAID = ("built", "fixed", "no-change", "stuck"), 20, 1000
# A round's head is a commit id the worker read back (40 hex digits, or 64 in a sha256
# repository) and no longer: what an owner or a signal puts in a detail is not taken at
# the length it arrives with, because the rounds ride in every later fix's brief.
HEAD = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
PERSON_OWNER = "person"  # the owner of a state only a person's decision request leaves
# The work states a round of no progress stops (version 8, SY-DEC-034), and the cause it gives.
PROGRESS, NO_PROGRESS = ("fixing", REVIEWING), "no-progress"
#: The cause of the stop a person-only outcome holds an item at on a table with no decision.
PERSON_STOP = "person-stop"
# On a check's outcome (sy-unrelated-failure-base-merge-progress): the heads its head is, with
# only merges of the base on top (the CI adapter's branch updates), nearest first. For the
# progress guard such a head counts as each of them, by the rule `MergeAdapter._reviewed` holds.
BASE_MERGED_FROM = "base_merged_from"


#: The most bytes the review findings a call's rounds quote take together, as they are here: what
#: the workflow keeps and sends. What they take in a brief (escaped twice, beside the rest of it)
#: only the brief can measure: it says them shorter when they do not fit (`lane.worker.brief`).
FINDINGS_SAID = 128 * 1024


def _cut(said: str, bound: int) -> str:
    """`said` in at most `bound` characters. When that cuts it, its last unbroken word is left out:
    a part of a credential is one no redaction knows any more (R7)."""
    if len(said) <= bound:
        return said
    words = said[:bound].rsplit(None, 1)
    return words[0] if len(words) == 2 else ""


def _findings_said(detail: Mapping[str, Any], history: list[dict[str, Any]]) -> str:
    """A review's findings as the round before it records them: every one whole, never cut (a
    list cut part way reads as the whole list). When the rounds already quote `FINDINGS_SAID`
    bytes with them, every one by key and kind, and the text says so: the fix they are sent to
    has them whole as its own findings."""
    findings = detail.get("findings")
    if not findings:
        return ""
    whole = str(findings)
    quoted = sum(len(str(entry.get("output", "")).encode()) for entry in history)
    if quoted + len(whole.encode()) <= FINDINGS_SAID or not isinstance(findings, list):
        return whole
    return _named_only(findings)


def _named_only(findings: list[Any]) -> str:
    """`findings` by key and kind, and that this is all of them."""
    named = [
        {k: f[k] for k in ("key", "kind") if k in f} for f in findings if isinstance(f, Mapping)
    ]
    return f"{len(findings)} findings, by key and kind only (too long to quote again): {named}"


def named_only(said: str) -> str | None:
    """What a round says of its review's findings, quoted whole (`_findings_said`), with every
    one by key and kind only; None when `said` is no such quote."""
    try:
        findings = ast.literal_eval(said)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None
    return _named_only(findings) if isinstance(findings, list) else None


@dataclass(frozen=True)
class Rules:
    """The rules the workflow applies to a table, by state name.

    Up to rules level 8 they are the ones this module held in code, each from the table version
    that brought it, so an item replays on exactly the rules it ran on. From level 9 (SY-DEC-040,
    amended 2026-12-06) every one is read from the table (`State.review`, `probe`, `history`,
    `progress`, `release`, `not_by_table`, `always_person`; the table's `[history]`)."""

    bounded: bool  # the table's own answer is given once, then a person is asked
    via_queue: bool  # work after a slot was given back goes through the queue first
    releases: frozenset[str]  # states whose stay gives the lane slot back
    review: Mapping[str, tuple[str, ...]]  # review states, and the finding kinds that block
    probe: frozenset[str]  # states whose owner is asked once at the limit
    history_to: frozenset[str]  # states whose owner call carries the item's rounds
    rounds: tuple[str, ...]  # outcomes that end a round
    keep: int  # rounds kept
    said: int  # characters kept of what a round said (a review's findings: _findings_said)
    progress: frozenset[str]  # states a round of no progress stops
    # By the state a head may not come back to: the outcomes that leave the head unchanged.
    unchanged_by: Mapping[str, frozenset[str]]
    # By decision state: the causes and outcomes its table answer is never given to, and the
    # causes a person answers whatever answers first.
    never_causes: Mapping[str, frozenset[str]]
    never_outcomes: Mapping[str, frozenset[str]]
    always_person: Mapping[str, frozenset[str]]


def _base_merged_from(detail: Mapping[str, Any]) -> list[str]:
    """The heads a check's outcome says its head is with only merges of the base on top
    (`BASE_MERGED_FROM`): none when it says none, or says it in any other shape."""
    said = detail.get(BASE_MERGED_FROM)
    if not isinstance(said, list):
        return []
    return [h for h in said if isinstance(h, str) and HEAD.fullmatch(h)]


def rules_of(table: StateTable) -> Rules:
    states, v = table.states.values(), table.version
    deciders = [s.name for s in states if s.decision]
    if v < RULES_IN_TABLE:
        return Rules(
            bounded=v > 1,
            via_queue=v > 2,
            releases=frozenset(s.name for s in states if s.owner == PERSON_OWNER),
            review={REVIEWING: BLOCKING} if v > 3 else {},
            probe=frozenset({CHECKING}) if v > 4 else frozenset(),
            history_to=frozenset({"fixing"}) if v > 6 else frozenset(),
            rounds=ROUNDS,
            keep=KEPT,
            said=SAID,
            progress=frozenset(PROGRESS) if v > 7 else frozenset(),
            unchanged_by={"fixing": frozenset({"no-change"})} if v > 7 else {},
            never_causes={d: frozenset({"rounds", NO_PROGRESS}) for d in deciders},
            never_outcomes={d: frozenset({"stuck"}) for d in deciders},
            always_person={d: frozenset({NO_PROGRESS}) for d in deciders},
        )
    history = table.history or {}
    deciding = [s for s in states if s.decision]
    return Rules(
        bounded=True,
        via_queue=True,
        releases=frozenset(s.name for s in states if s.release),
        review={s.name: s.review for s in states if s.review is not None},
        probe=frozenset(s.name for s in states if s.probe),
        history_to=frozenset(s.name for s in states if s.history),
        rounds=tuple(history.get("rounds", ())),
        keep=int(history.get("keep", 1)),
        said=int(history.get("said", 1)),
        progress=frozenset(s.name for s in states if s.progress),
        unchanged_by={s.name: frozenset(s.unchanged_by) for s in states if s.unchanged_by},
        never_causes={s.name: frozenset(s.not_by_table.get("causes", ())) for s in deciding},
        never_outcomes={s.name: frozenset(s.not_by_table.get("outcomes", ())) for s in deciding},
        always_person={s.name: frozenset(s.always_person) for s in deciding},
    )


def _without_ended(detail: Mapping[str, Any]) -> dict[str, Any]:
    """`detail` without an @ended reply's reason (ENDED_REASON)."""
    return {k: v for k, v in detail.items() if k != ENDED_REASON}


def _extended(state: State, began: datetime, deadline: datetime, now: datetime) -> datetime | None:
    """The new deadline of a stay whose run is still in progress at `deadline`: one limit more
    (its declared duration, else what it was), never past `began` plus the state's `running`
    ceiling. None when the ceiling is reached: the limit then does what it does."""
    assert state.running is not None
    step = state.limit.duration if state.limit and state.limit.duration else deadline - began
    later = min(max(deadline, now) + step, began + state.running)
    return later if later > deadline and later > now else None


def asked_state(table: StateTable, question: Payload) -> str:
    """The state a person's answer to `question` goes back to: the state of the question an
    escalation recorded in the detail (`{"need": .., "question": {"state": ..}}`), when that is
    a work state of the table; else `@origin`, the stay the decision came from."""
    detail = question.get("detail")
    asked = detail.get("question") if isinstance(detail, Mapping) else None
    named = asked.get("state") if isinstance(asked, Mapping) else None
    found = table.states.get(named) if isinstance(named, str) else None
    if found is not None and not (found.decision or found.terminal or found.queue):
        return found.name
    return ORIGIN


def _asked_outcome(question: Payload) -> Any:
    """The outcome of the question a decision answers: the one an escalation recorded in the
    detail (`{"need": .., "question": {"outcome": ..}}`), else the decision's own."""
    detail = question.get("detail")
    asked = detail.get("question") if isinstance(detail, Mapping) else None
    return (asked if isinstance(asked, Mapping) else question).get("outcome")


def _asked_detail(question: Payload) -> Mapping[str, Any]:
    """The detail of the question a decision answers: the one an escalation recorded
    (`{"need": .., "question": {"detail": ..}}`), else the decision's own; {} when none."""
    detail = question.get("detail")
    asked = detail.get("question") if isinstance(detail, Mapping) else None
    held = (asked if isinstance(asked, Mapping) else question).get("detail")
    return held if isinstance(held, Mapping) else {}


def _held_review_findings(question: Payload) -> list[Any] | None:
    """The findings a review of a fix's diff held for a person (rule fix-diff-review), whole as
    the review wrote them, when that is the question a decision answers; else None."""
    held = _asked_detail(question)
    if held.get("rule") != FIX_DIFF_RULE or not isinstance(held.get("findings"), list):
        return None
    return [f for f in held["findings"] if isinstance(f, Mapping)]


def _whole_held_findings(question: Payload) -> list[Any] | None:
    """The held review's findings (`_held_review_findings`) only when its report is proven whole
    (WHOLE: read back by its digest, or counted 0 left out by a worker that counts), names no
    overflow slot and no earlier finding whose
    answer is unknown. A report cut to fit may have left out a finding the next fix would never
    be handed (R9): a person answers it, as before. None when not whole or none were held."""
    held = _held_review_findings(question)
    detail = _asked_detail(question)
    dropped = detail.get("dropped")
    record = detail.get("fix_diff")
    unknown = record.get("unknown") if isinstance(record, Mapping) else None
    # Proven whole (WHOLE): by its digest, or by a worker's explicit count of 0. A `dropped` of 0
    # alone is no proof: a kernel before the proof recorded 0 for a report that said nothing.
    proof = detail.get(WHOLE)
    counted = proof == WHOLE_BY_COUNT and type(dropped) is int and dropped == 0
    proven = proof == WHOLE_BY_DIGEST and not (type(dropped) is int and dropped > 0)
    whole = (counted or proven) and not unknown and not detail.get("unknown")
    if not held or not whole or any(f.get("key") == OVERFLOW_KEY for f in held):
        return None
    return held


def _auto_direct_fix(table: StateTable, origin: State | None) -> str | None:
    """The fix Job an automatic direct sends the item to: the state the review stay that raised
    the hold sends its findings to (`origin`'s `findings`), when that is a work state an executor
    owns; else None, and a person answers."""
    fix = origin.next.get("findings") if origin is not None else None
    found = table.states.get(fix) if isinstance(fix, str) else None
    if found is None or found.decision or found.terminal or found.queue:
        return None
    return found.name if found.owner == EXECUTOR and found.name in FIX_MODE_STATES else None


def _auto_direct_detail(question: Payload, held: list[Any]) -> dict[str, Any]:
    """What the fix a table's own `direct` (`auto-direct`) sends the item to is handed: the head
    the held review saw and its findings whole, as a person's direct with carry_held hands
    them (the findings, as data, are the fix's to answer by key)."""
    head = _asked_detail(question).get("head")
    return {
        "answered": {"answer": DIRECT, "auto": True},
        **({"head": head} if isinstance(head, str) else {}),
        "finding": f"{DIRECT}: one more fix round for the findings the review of the fix's diff"
        f" held ({_asked_outcome(question)}), answered by the table (auto-direct)",
        "findings": held,
    }


def _asked_needs(question: Payload) -> list[str]:
    """The needs the question a decision answers named (an unknown-need question's `needs`)."""
    held = _asked_detail(question)
    if not held:
        return []
    listed = held.get("needs")
    needs = listed if isinstance(listed, list) else [held.get("need")]
    return [need for need in needs if isinstance(need, str)]


def fix_state(table: StateTable, rules: Rules, question: Payload, reviewed: bool) -> str:
    """The state a person's words for the work (`@fix`, D3) send the item to: once the item had
    its review, the fix the review's findings go to; before it, the build, which continues the
    item's branch and goes on to the checks and the review (a fix before the review would lead
    from its checks straight to the merge). Else the state of the question asked. A design its
    one revision round did not agree (`unagreed`, SY-DEC-046) goes back to the designer, the
    state its review's `revise` leads to: a person's words are direction for a new design."""
    asked = table.states.get(asked_state(table, question))
    redesign = asked.next.get("revise") if asked is not None else None
    if _asked_outcome(question) == UNAGREED and redesign in table.states:
        return str(redesign)
    if reviewed:
        for name in rules.review:
            fix = table.state(name).next.get("findings")
            if fix is not None and fix in table.states:
                return fix
    build = next(
        (s.name for s in table.states.values() if s.owner == EXECUTOR and "built" in s.next),
        None,
    )
    return build if build is not None else asked_state(table, question)


class _Attempt:
    """The item's attempt as the evidence judges it (SY-DEC-049): how many blocking findings its
    last review left open, and what the last attempt that ended without progress ended with. It
    counts findings, never rounds or attempts. What the reviews found stays on the item's record
    (`sortyard.kernel.store.Items.earlier_attempts`), not here."""

    def __init__(self, before: _Attempt | None = None) -> None:
        self.number: int = 1 if before is None else before.number + 1
        #: The blocking findings the last attempt that ended without progress ended with; one a
        #: person ended says nothing of that, so what an earlier one ended with still stands.
        self.ended_with: int | None = None
        self.open: int | None = None  # blocking findings its last review left open
        self.fixed = False  # a fix ended, with an answer or a commit, since that review
        self.over: bool = False  # that review found no progress
        if before is not None:
            self.ended_with = before.open if before.over else before.ended_with

    def reviewed(
        self, verdict: str, detail: Mapping[str, Any], kinds: tuple[str, ...]
    ) -> str | None:
        """Take a review's verdict: why the attempt is over, or None when it goes on. Commits
        after an approval are no fix of findings, so the count begins again at one."""
        found = [f for f in detail.get("findings") or [] if isinstance(f, Mapping)]
        before, fixed = self.open, self.fixed
        self.fixed = False
        self.open = sum(f.get("kind") in kinds for f in found) if verdict == "findings" else None
        self.over = bool(fixed and before is not None and self.open and self.open >= before)
        if not self.over:
            return None
        return (
            f"the last fix left {self.open} blocking finding(s) open, and {before} were open"
            " before it"
        )

    def follows(self) -> str:
        """Which answer of `attempt-over` follows an attempt that ended without progress."""
        closer = self.ended_with is None or (self.open is not None and self.open < self.ended_with)
        return "again" if closer else "stop"


class _Inputs:
    """The item's input signals, in arrival order: outcomes for the current stay, and requests.

    Requests are kept until the workflow can put them to a decision, each once (by its id).
    Outcomes are for one stay: on entering a new stay the ones that already arrived are
    dropped, since they answer an earlier one; on resuming a stay they are kept.
    """

    def __init__(self, ctx: Context, take_requests: bool) -> None:
        self._ctx, self._take_requests = ctx, take_requests
        self._kept: list[Any] = []
        self._seen: set[str] = set()
        self.requests: list[dict[str, Any]] = []
        #: The item's current stay (its sequence). A request bound to a stay (`stay`, D3: the
        #: one whose question it answers, as requestItemChange read it) is taken only in that
        #: stay: once the item has moved on, the question it was checked against is gone.
        self.stay = 0
        #: Whether the merge adapter said it enqueued this stay's head (QUEUED_OUTCOME), noted
        #: only when `queue` (a workflow with MERGE_QUEUE); reset on entering a new stay.
        self.queue = False
        self.queued = False
        #: The stats of the Job whose outcome ended the current stay (JOB_STATS), until the next
        #: record step closes that stay with them.
        self.stats: dict[str, int] = {}

    def _new_request(self, received: Any) -> dict[str, Any] | None:
        request = _request(received) if self._take_requests else None
        if request is None or str(request.get("id")) in self._seen:
            return None
        self._seen.add(str(request.get("id")))
        bound = request.get("stay")
        if isinstance(bound, int) and bound != self.stay:
            return None
        return request

    def enter(self, resuming: bool) -> None:
        if not resuming:
            self.queued = False
        arrived = [*self._kept, *self._ctx.drain_signals(INPUT_SIGNAL)]
        self._kept = []
        for received in arrived:
            request = self._new_request(received)
            if request is not None:
                self.requests.append(request)
            elif resuming and _request(received) is None:
                self._kept.append(received)

    async def next(
        self, state: State, dispatch: int, deadline: datetime | None
    ) -> tuple[str, dict[str, Any]] | None:
        """The next outcome the state knows, for this stay, or (`REQUESTED`, a request);
        nothing once the deadline passes.

        Inputs for another state or another stay, inputs that are not understood and outcomes
        the state does not know are passed over: the item keeps waiting, inside its limit.
        """
        while True:
            if self.requests:
                return REQUESTED, self.requests.pop(0)
            if self._kept:
                received = self._kept.pop(0)
            else:
                remaining = None if deadline is None else deadline - self._ctx.now()
                if remaining is not None and remaining <= timedelta(0):
                    return None
                try:
                    received = await self._ctx.wait_signal(INPUT_SIGNAL, timeout=remaining)
                except TimeoutError:
                    return None
            if (
                isinstance(received, Mapping)
                and received.get("kind") == "outcome"
                and received.get("state") == state.name
                and received.get("dispatch") in (None, dispatch)
            ):
                outcome = _outcome(received)
                if self.queue and outcome is not None and outcome[0] == QUEUED_OUTCOME:
                    self.queued = True  # sy-merge-queue-v3: noted, and passed over
                    continue
                if _takes(self._ctx, state, outcome):
                    self.stats = clean_stats(received.get(JOB_STATS))
                    return outcome
                if outcome is not None and received.get(JOB_ENDED) is True:
                    self.stats = clean_stats(received.get(JOB_STATS))
                    why = f"the Job ended with {outcome[0]}, which {state.name} does not take"
                    return ENDED, {"reason": why, "route": "failure"}
            request = self._new_request(received)
            if request is not None:
                return REQUESTED, request


#: The key under which the lane names why a result it read whole stops for a person (a design
#: disagreement, a repeated finding no design is for): recorded as that cause, not a pipeline
#: fault (sy-design-routing-narrow).
PERSON_STOP_CAUSE = "person_stop"

#: The workflow version patch (Context.patched) behind the person's stop on a person-only outcome
#: and the person route forced for a held review (sy-fix-diff-hold-auto-direct): a history
#: recorded before it replays as it ran. It is asked only where it changes what the item does.
PERSON_STOP_PATCH = "sy-fix-diff-hold-person-stop"


def _person_only(ctx: Context, outcome: tuple[str, Mapping[str, Any]] | None) -> bool:
    """Whether an owner's outcome is one only a person answers (R9, review-result-lost-on-
    repack): a PERSON_ONLY outcome, or one the lane marked PERSON_ONLY_MARK (a review result no
    one could read whole, or a fix-diff hold on a table that does not take unanswered-after-fix,
    whatever outcome name the pinned table gave it). Only on a run under PERSON_STOP_PATCH."""
    if outcome is None:
        return False
    question = {"cause": "outcome", "outcome": outcome[0], "detail": outcome[1]}
    return policies.person_only(question) and ctx.patched(PERSON_STOP_PATCH)


#: The workflow version patch behind holding a person-only stop at its timer's expiry (R9,
#: review-result-lost-on-repack): a stay entered before PERSON_STOP_PATCH (its timer armed) is
#: held when that timer fires after this code is deployed; a history that took the default
#: before it replays as it ran.
EXPIRY_HOLD_PATCH = "sy-fix-diff-hold-expiry-hold"


def _person_only_question(question: Mapping[str, Any]) -> bool:
    """Whether a decision's question only a person answers (R9): one policies.person_only names
    (PERSON_ONLY, or marked PERSON_ONLY_MARK). An outcome in no such form (a legacy record, say)
    is not classified by shape: a fix it would send on with nothing to fix is held at dispatch
    instead (`_unfounded_fix`)."""
    return policies.person_only(question)


#: The workflow version patch behind holding, at dispatch, a fix with nothing to fix (R9,
#: review-result-lost-on-repack): a history that dispatched such a fix before replays as it ran.
FIX_DISPATCH_HOLD_PATCH = "sy-fix-dispatch-hold"


def _unfounded_fix(state: State, detail: Mapping[str, Any], directed: bool) -> bool:
    """Whether entering `state` would dispatch a fixer with nothing to fix (R9): a fix-mode
    work state whose stay is handed no finding (no `findings` entry, no `finding` text), not
    sent by a person's direction or an owner (`directed`: a person's request answered the
    decision that led here, or an owner's own outcome, a review's findings or a red check, the
    table routes here).
    Whatever route led here (a timer's default, a decision's, an on-repeat wait's, any table,
    level or record shape), the item is held for a person instead."""
    if state.owner != EXECUTOR or state.name not in FIX_MODE_STATES or directed:
        return False
    findings = detail.get("findings")
    if isinstance(findings, list) and any(isinstance(f, Mapping) for f in findings):
        return False
    finding = detail.get("finding")
    return not (isinstance(finding, str) and finding.strip())


def _person_only_stay(detail: Mapping[str, Any]) -> bool:
    """Whether a stay is a stop for a person-only question (R9): the question it waits on (an
    escalation's `{"need": .., "question": ..}`) is a review result no one could read whole
    (marked PERSON_ONLY_MARK, or PERSON_ONLY) or a review that held its head (a
    fix-diff hold of a security or data-loss finding)."""
    question = detail.get("question")
    if not isinstance(question, Mapping) or question.get("cause") != "outcome":
        return False
    return (
        _person_only_question(question)
        or question.get("outcome") in HELD
        or _asked_detail(question).get("rule") == FIX_DIFF_RULE
    )


def _takes(ctx: Context, state: State, outcome: tuple[str, Mapping[str, Any]] | None) -> bool:
    """Whether `state`'s stay ends on `outcome`: one its table routes, the owner's ENDED, or a
    person-only one (`_person_only`), which ends the stay at a person's stop whatever the
    pinned table routes, so it is never passed over, nor turned into an ordinary failure."""
    if outcome is None:
        return False
    return outcome[0] in state.next or outcome[0] == ENDED or _person_only(ctx, outcome)


def _person_answer(state: State, table: StateTable) -> str | None:
    """The decision's answer that puts the item to a person (a state the person owns): its
    on-repeat answer when that leads to one, else `escalate`, else the first that does; None
    when no answer does."""
    assert state.default is not None
    order = [state.default.on_repeat, "escalate", *state.next]
    for answer in order:
        found = table.states.get(state.next.get(answer or "", ""))
        if found is not None and found.owner == PERSON_OWNER:
            return answer
    return None


async def _hold_for_person(
    inputs: _Inputs, state: State, dispatch: int
) -> tuple[str, dict[str, Any]]:
    """A person-only stop's stay (R9): no owner is dispatched and no limit runs, so neither the
    state's default nor an on-repeat wait's ever moves the item on (a fixer sent without the
    review's findings). Only a person leaves it: a decision request, or an answer the person
    gives the state they own (an ask, on a table with no decision). Anything else is passed
    over."""
    while True:
        outcome = await inputs.next(state, dispatch, None)
        if outcome is None:  # no deadline: only on a signal it does not take; wait on
            continue
        if outcome[0] == REQUESTED:
            return outcome
        if state.owner == PERSON_OWNER and outcome[0] in state.next:
            return outcome


def _person_state(table: StateTable) -> str | None:
    """The state a person's stop goes to on a table with no decision: the first the person owns
    (an ask, sortyard.kernel.asks, whose stay gives the lane slot back)."""
    return next((s.name for s in table.states.values() if s.owner == PERSON_OWNER), None)


def _granted_waived_held(
    question: Payload, detail: Mapping[str, Any], answer: str, source: str
) -> bool:
    """Whether a decision's answer is a checked waiver of a held fix-diff review: a person's
    request checked against the item's question (`via`), sent by a role the item's decision
    policy granted it (marked GRANTED_HELD; an admin, on a request from before), closing the
    held review by its stay (`closed.held`), with the held review's head. An automatic answer
    (a policy's own, the item's default, the table's) carries no such request and approves
    nothing."""
    request = question.get("request")
    if source != "policy" or not isinstance(request, Mapping):
        return False
    by = request.get("by")
    closed = detail.get("closed")
    head = detail.get("head")
    # Whoever the item's pinned decision policy granted it (I156): a marked request's sender, by
    # any role; an unmarked one (recorded before the mark) only an admin, as it ran.
    granted = request.get(GRANTED_HELD) is True or (
        isinstance(by, Mapping) and by.get("role") == "admin"
    )
    return (
        request.get("via") == policies.CHECKED
        and isinstance(by, Mapping)
        and granted
        and answer in policies.CLOSING
        and isinstance(closed, Mapping)
        and closed.get("answer") == answer
        and closed.get("held") is not None
        and isinstance(head, str)
        and HEAD.fullmatch(head) is not None
    )


def _scope_growth_waived(
    question: Payload, detail: Mapping[str, Any], answer: str, source: str
) -> bool:
    """Whether a decision's answer is a person's accepting answer (waive, accept-out-of-scope;
    a defer there is as before) at a scope-growth stop (sy-scope-waive-carries-to-merge): a
    request checked against the item's question (`via`), from a role a request may be sent
    with, closing the review of a fix's diff that approved but was held because the scope
    growth reported to it was not all accepted (rule scope-growth, `closed.held`), with that
    review's head. It is the explicit acceptance the scope-growth rule asks for: the growth
    reported up to the stop is accepted and the head the review approved is approved for
    merging. The decision policy decides who may give it; a security or data-loss finding is
    never held under this rule (its entries are all of kind other). An automatic answer carries
    no such request."""
    request = question.get("request")
    if source != "policy" or not isinstance(request, Mapping):
        return False
    if _asked_detail(question).get("rule") != SCOPE_GROWTH_RULE:
        return False
    by = request.get("by")
    closed = detail.get("closed")
    head = detail.get("head")
    return (
        request.get("via") == policies.CHECKED
        and isinstance(by, Mapping)
        and by.get("role") in policies.ROLES
        and answer in policies.SCOPE_ACCEPTING
        and isinstance(closed, Mapping)
        and closed.get("answer") == answer
        and closed.get("held") is not None
        and isinstance(head, str)
        and HEAD.fullmatch(head) is not None
    )


def _unknown_options(table: StateTable, state: State) -> tuple[str, ...]:
    """The answers the decision a planner's unknown-need leads to lists for that cause, as
    getItem and requestItemChange read them from the pinned table (a cause it does not name is
    a limit's); empty when the table lists none for its decision."""
    target = table.states.get(state.next.get(UNKNOWN_NEED, ""))
    if target is None or not target.answers:
        return ()
    return tuple(target.answers.get(UNKNOWN_NEED, target.answers.get("limit", ())))


def _reviews(rules: Rules, state: State) -> bool:
    """Whether a stay is a review: the table marks it one, or a reviewer owns it."""
    return state.name in rules.review or state.owner == REVIEWER_OWNER


def _pull_at_approval(table: StateTable, rules: Rules, state: State) -> bool:
    """Whether a stay's pull request opens at a review's approval (PULL_AT_APPROVAL): a build
    stay whose `built` goes to a review, or a review stay whose approval goes to a check stay,
    on a table where some build goes to its review first."""
    first = [
        s for s in table.states.values() if s.owner == EXECUTOR and _review_named(table, rules, s)
    ]
    if not first:
        return False
    if state.owner == EXECUTOR:
        return _review_named(table, rules, state)
    approved = table.states.get(state.next.get("approved", ""))
    return _reviews(rules, state) and approved is not None and approved.owner == CI_OWNER


def _review_named(table: StateTable, rules: Rules, state: State) -> bool:
    """Whether the state's `built` outcome goes to a review state."""
    after = table.states.get(state.next.get("built", ""))
    return after is not None and _reviews(rules, after)


def _rechecked(
    table: StateTable,
    rules: Rules,
    state: State,
    outcome: str,
    stay: Mapping[str, Any],
    after: str,
    detail: dict[str, Any],
    move: dict[str, Any],
    deciders: list[State],
    routes: bool,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Where a stay a granted recheck of an unanswered-after-fix question led to goes on
    (policy.RECHECK_HELD, FULL_REVIEW on its detail). In a workflow started with the merge
    gate's routes (`routes`, MERGE_GATE), a check's outcome on the head the held review saw is
    no progress (no new head): the no-progress decision, before any review or fix. Without them
    the item goes on to its review, a full one, as the release before the routes (5496dcb8)
    schedules it, so a rollback replays it.
    Else the two values go on with every outcome that leads to another work stay (the checks, a
    wait, a fix of a red check and its way back to the checks, a review's `moved`) until a
    review's verdict (a full one) or a decision ends the recheck. A stay without them (every
    history from before, every table without a decision) goes on as it did."""
    held = stay.get(policies.RECHECK_HELD)
    if stay.get(policies.FULL_REVIEW) is not True or not isinstance(held, str) or not deciders:
        return after, detail, move
    checks = state.owner == CI_OWNER or state.name in rules.probe
    head = detail.get("head")
    if routes and checks and isinstance(head, str) and head == held:
        why = (
            f"no new head: a recheck was asked of a review held as {UNANSWERED_AFTER_FIX}, but"
            f" head {head} is the one that review saw; nothing new to review"
        )
        return deciders[0].name, {**detail, "reason": why}, {**move, "cause": NO_PROGRESS}
    ended = _reviews(rules, state) and outcome in VERDICTS  # a review's verdict ends it
    target = table.state(after)
    if not ended and not (target.decision or target.terminal):
        detail = {**detail, policies.RECHECK_HELD: held, policies.FULL_REVIEW: True}
    return after, detail, move


async def item_workflow(ctx: Context, arg: Any) -> dict[str, Any]:
    table = from_record(arg["table"])
    rules = rules_of(table)
    item, tenant, tier = arg["item"], arg["tenant"], arg["risk_tier"]
    who = {"item": item, "tenant": tenant}
    item_default: Any = arg.get("decision_default")

    state = table.state(table.initial)
    origin: State | None = None
    detail: dict[str, Any] = {}
    retries_used: dict[str, int] = {}
    findings: list[str] = []
    rounds = 0  # stays entered with a finding since a person last decided (to version 6)
    history: list[dict[str, Any]] = []  # each build and fix round, and the finding after it
    recorded: list[Any] | None = None  # the full review's findings, once it gave a verdict (v4)
    # Since the last decision (version 8): the work an outcome sent the item to, as (state,
    # head, finding), and the heads a fix left unchanged (no-change).
    worked: set[tuple[str, str, str | None]] = set()
    unchanged: set[tuple[str, str]] = set()  # (the state it may not come back to, the head)
    # The head the last check failed on (its outcome sent the item to a fix), else None; and,
    # after a marked recheck request was answered recheck, that head, until the next check's
    # outcome (sy-recheck-needs-new-input): a check failing on it again is not a fix round.
    failed_on: str | None = None
    recheck_of: str | None = None
    table_answered: list[list[Any]] = []  # the questions the table has answered
    # The outcomes the table has answered direct itself on this item (`auto-direct`): each once.
    auto_directed: set[str] = set()
    attempt: dict[str, int] = {}
    # The last decision: what was asked and what was answered. Cleared when an owner's
    # outcome moves the item on, so only a decision that comes straight back repeats.
    last_decision: list[Any] | None = None
    # How the item came to enter `state`; written into the transition event.
    move: dict[str, Any] = {"from_state": None, "from_kind": None, "cause": "start"}
    sequence = 0
    # The decision a request is put to first (`states.request_decision`, the rule
    # policy.rechecks reads a pinned table by): every `deciders[0]` below is that one.
    first = request_decision(table)
    deciders = [first] if first is not None else []
    deciders += [s for s in table.states.values() if s.decision and s is not first]
    inputs = _Inputs(ctx, take_requests=bool(deciders))
    inputs.queue = arg.get(MERGE_QUEUE) is True
    # The stay a request interrupted (state, dispatch, deadline), and the one to resume next.
    interrupted: tuple[str, int, datetime | None] | None = None
    resume: tuple[str, int, datetime | None] | None = None
    # The work a decision sent the item to, and its detail, held until the scheduler grants a slot.
    then: tuple[str, dict[str, Any]] | None = None
    reviewed = False  # a review stay gave its verdict (D3: where `@fix` leads)
    revised = 0  # a non-code delivery review's revise outcomes (sy-noncode-route)
    # A person-only outcome on a table with no decision state: the item holds for a person.
    person_stop = False
    # A person-only hold (R9: a review result no one read whole, a held security or data-loss
    # finding): the next stay entered is the person's stop. `held_stay` is that stay's dispatch,
    # kept while a request interrupts and resumes it. See `_hold_for_person`.
    person_hold = False
    held_stay: int | None = None
    # A person's request answered the last decision (its direction is for the work it leads to,
    # through a queue's grant too): a fix it sends is never held as one with nothing to fix.
    directed = False
    # The last move was an owner's own outcome routed by the table (a review's findings, a red
    # check, a merge conflict): that owner sent the work, not a timer, default or decision.
    owner_routed = False
    # The findings the last stay was handed (a fix's): what a person's answer to its question
    # carries on (D3, `carry` in the decision's detail), so they are never dropped.
    handed: list[Any] = []
    # The needs the lane file does not declare that a person answered proceed or re-scope for
    # (G3): the planning stage is told them, so planning again (after a later wait) does not ask
    # again. Only a table with a planning stage asks, so an older item's calls are unchanged.
    settled: list[str] = []
    # The gap items an add-to-set answer's wait waits on (G3), by id: the ledger of the
    # lane-file changes a person asked for, which the planning stage is told, as `settled`.
    added: list[str] = []
    # The merge gate (R9): each head's effective verdict, the latest a review gave on it
    # (`approved` or `findings`; a checked, granted waiver of a held fix-diff review counts as an
    # approval of its head), and the head of the last such verdict (a new head's review is of
    # its diff since that one). Kept on any table at level 9 on; it routes a head no review
    # approved away from a merge stay only in a workflow started with the gate (MERGE_GATE), so
    # an older history replays as it ran, its merge stays naming no approval the adapter takes.
    gated = table.version > 8
    routes = gated and bool(deciders) and arg.get(MERGE_GATE) is True
    verdict_of: dict[str, str] = {}
    last_verdict: str | None = None
    built_resets = arg.get(BUILT_RESETS) is True
    # A head built (with BUILT_RESETS) is reviewed whole until a review gives its verdict: the
    # review after the build is a full one of the change against the base (FULL_REVIEW), with
    # no baseline (`since`) of an earlier verdict, whichever stays (its checks, a `moved`) lead
    # to it (sy-review-before-ci, "a rebuilt head is reviewed whole").
    whole_review = False
    # The attempt the item is in, on a table that ends one on evidence (SY-DEC-049); else None.
    tried = _Attempt() if any(s.attempt_over is not None for s in deciders) else None

    began = ctx.now()  # when the current stay began (a `running` ceiling counts from it)
    while True:
        if (
            gated
            and state.owner == MERGE_OWNER
            and not (resume is not None and resume[0] == state.name)
        ):
            # The common handoff into any merge stay (R9): whatever route led here (an
            # approval, a waiver's checks, a retry, a decision's resume), the head to merge
            # must be one whose effective verdict is an approval, exactly. The stay names it
            # (APPROVED), the merge adapter's sole authorization; None authorizes nothing.
            candidate = detail.get("head")
            valid = isinstance(candidate, str) and HEAD.fullmatch(candidate) is not None
            approved = valid and verdict_of.get(str(candidate)) == "approved"
            detail = {**detail, APPROVED: candidate if approved else None}
            unseen = valid and str(candidate) not in verdict_of
            # A fix that answered its findings and left the reviewed head as it was (already
            # fixed, stale): what is open is a review's to say (SY-DEC-049), so it has one.
            # With the routes off its merge stay names no approved head, and the merge adapter
            # sends it to that review.
            replied = tried is not None and tried.fixed and valid
            if routes and (unseen or replied) and not approved and UNREVIEWED in state.next:
                # A head no review saw (a fix's, a base update's): reviewed first, for its
                # diff since the last verdict's head, as the merge adapter's `unreviewed`
                # sends it (T2, the fix-diff baseline); no merge stay is entered for it.
                since = {"since": last_verdict} if last_verdict not in (None, candidate) else {}
                detail = {"head": candidate, **since}
                move = {**move, "cause": UNREVIEWED, "outcome": UNREVIEWED}
                recorded = None
                state = table.state(state.next[UNREVIEWED])
                continue
            if routes and not approved and valid:
                # Findings or a held review are its effective verdict (a refusal, a waive or a
                # fix that left it as it was approves nothing), or no review saw it and the
                # table's merging cannot send it to one: a person decides. A stay with no valid
                # head enters naming no approval (None), which the merge adapter never merges:
                # it sends the item back to a review, or to a person.
                why = f"no review approved head {candidate}, so it is not merged"
                detail, move = {**detail, "reason": why}, {**move, "cause": UNAPPROVED}
                if origin is None or origin.decision:
                    origin = state
                state = deciders[0]
                continue
        if (
            not (resume is not None and resume[0] == state.name)
            and _unfounded_fix(state, detail, directed or owner_routed)
            and ctx.patched(FIX_DISPATCH_HOLD_PATCH)
        ):
            # The one place a fixer is dispatched from (R9, review-result-lost-on-repack): a fix
            # stay never opens with nothing to fix and no person's direction, whatever route led
            # here (a timer's default, a decision's, an on-repeat wait's, any table or level, any
            # record shape). The item goes to the person's stop instead (the decision's person
            # route, else the table's first person-owned state), held there with no timer and
            # no default until a person answers (`_hold_for_person`); with neither, in place.
            why = f"{state.name} would be sent with no finding to fix and no person's direction"
            question = {
                **who,
                "state": origin.name if origin is not None else None,
                "cause": move.get("cause"),
                **{key: move.get(key) for key in ("outcome", "default", "action")},
                "detail": detail,
            }
            routed = None
            if deciders and deciders[0].default is not None:
                answer_to = _person_answer(deciders[0], table)
                routed = deciders[0].next.get(answer_to) if answer_to is not None else None
            asked_of = routed if routed in table.states else _person_state(table)
            detail = {"need": NEED, "question": question, "reason": why}
            move = {**move, "cause": PERSON_STOP, "reason": why}
            if asked_of is None:
                person_stop = True  # no person-owned state: held in place, nothing dispatched
            else:
                person_hold = True
                state = table.state(asked_of)
                continue
        if not state.decision and not state.queue:
            directed = False  # a person's direction is for the work it leads to, once
        owner_routed = False
        # The reason an owner's @ended reply gave (ENDED_REASON) is on the detail of the stay
        # it ended into, and so on its run and on a decision's question, and on no other: one
        # place every entry passes, so no stay entered any other way (a limit, a timed need's
        # outcome, a decision's answer, a request) carries an earlier stay's reason.
        if ENDED_REASON in move:
            detail = {**detail, ENDED_REASON: move[ENDED_REASON]}
        elif ENDED_REASON in detail:
            detail = _without_ended(detail)
        entered = ctx.now()
        sequence += 1
        resumed = resume is not None and resume[0] == state.name
        if resume is not None and resumed:
            _, dispatch, deadline = resume
            limit = None if deadline is None else max(deadline - entered, timedelta(0))
        else:
            attempt[state.name] = attempt.get(state.name, 0) + 1
            dispatch = sequence
            if not state.decision:
                # The one place a person-only stop's stay is opened (R9): with no limit, so no
                # timer runs and no default (the table's, an on-repeat wait's) is ever applied;
                # only a person's request leaves it (`_hold_for_person`).
                held_stay = dispatch if person_hold else None
                person_hold = False
            limit = None
            if not person_stop and held_stay != dispatch:
                limit = _limit_for(state, tier, detail, entered)
            deadline = None if limit is None else entered + limit
        resume = None
        held = held_stay == dispatch and not state.decision
        if not resumed and not state.decision and move.get("from_state") != state.name:
            # When the stay began: a resumed one keeps its own, and so does one its default
            # retried (the retry does not restart CI, so the ceiling counts from the first).
            began = entered
        inputs.stay = sequence
        if not state.decision and not state.terminal:
            # A decision is a pass, not a stay: inputs wait for the stay that follows it.
            inputs.enter(resuming=resumed)
            if isinstance(detail.get("findings"), list):
                handed = list(detail["findings"])
        if _reviews(rules, state) and whole_review:
            detail = {**detail, policies.FULL_REVIEW: True}
        if _reviews(rules, state) and detail.get(policies.FULL_REVIEW) is True:
            # A granted recheck of a review held as unanswered-after-fix, on a new head (R9):
            # the whole change against the base and the spec, a full verdict. No verify round
            # of the record and no baseline (`since`) a fix-diff review would read. Its
            # `recorded` (None) pins the review to the checked head, whether or not the table
            # gives the state review rules: the worker reviews that commit, and only its verdict.
            recorded = None
            detail = {**{k: v for k, v in detail.items() if k != "since"}, "recorded": None}
        if state.name in rules.review:  # its review's record, on the stay (from version 4)
            detail = {**detail, "recorded": recorded}  # None: this stay is the full review
        # What the record and the owner are sent. From level 9 a review stay's also names the
        # kinds that block, which the worker packs a report by; they stay out of `detail`, which
        # decisions read, so a workflow replays alike on a release that does not send them.
        sent = detail
        if state.name in rules.review and table.version > 8:
            sent = {**detail, "blocking": list(rules.review[state.name])}
        if tried is not None and tried.fixed and state.name in rules.review:
            sent = {**sent, FIX_ENDED: True}
        # Its table takes it (sy-red-carries-failure; red-on-base, sy-red-on-base).
        offers = OUTPUT_UNAVAILABLE in state.next or RED_ON_BASE in state.next
        offers = offers or UNREVIEWED in state.next  # the merge adapter checks the review (T2)
        # A review whose table names unanswered-after-fix is told so (rule fix-diff-review): only
        # a table that names it sends it, so an item on an older table replays unchanged.
        offers = offers or UNANSWERED_AFTER_FIX in state.next
        # A review whose table declares refused (sy-review-refusal-outcome) is told so. Whether a
        # refusal is given on is the lane's, read from the item's pinned table at that point
        # (`refusal_routed`), whatever the stay was sent; an item on an older table replays
        # unchanged.
        offers = offers or REFUSED in state.next
        offers = offers or NOT_CLOSER in state.next  # its findings after a fix go on (SY-DEC-049)
        if table.version > 8 and (state.owner == EXECUTOR or offers):
            # The outcomes the state takes: a build asked for proof, a fix asked for an answer
            # per finding (SY-DEC-043). On the stay's detail, so a Job started again on another
            # credential is asked the same. A CI stay whose table takes output-unavailable is
            # told so too, so the CI adapter offers it only to a stay that takes it: an item on
            # a table without it is sent the same as before and replays unchanged.
            sent = {**sent, "outcomes": sorted(state.next)}
        if _pull_at_approval(table, rules, state):
            sent = {**sent, PULL_AT_APPROVAL: True}
        if inputs.queue and state.owner == MERGE_OWNER:
            # sy-merge-queue-v3: the merge adapter may answer QUEUED_OUTCOME (a workflow
            # started with MERGE_QUEUE only); an item started before replays unchanged.
            sent = {**sent, MERGE_QUEUE: True}
        if inputs.stats:
            # The stay this transition closes keeps its Job's stats, whatever route led here.
            left = move.get("left_detail") or {}
            move = {**move, "left_detail": {**left, JOB_STATS: inputs.stats}}
            inputs.stats = {}
        await ctx.step(
            RECORD_STEP,
            {
                **who,
                "sequence": sequence,
                "state": state.name,
                "state_kind": state.kind,
                "lifecycle": state.lifecycle,
                "owner": state.owner,
                "limit": state.limit.text if state.limit else None,
                "limit_seconds": None if limit is None else limit.total_seconds(),
                "deadline": None if deadline is None else deadline.isoformat(),
                "reason": state.reason,
                "dispatch": dispatch,
                "attempt": attempt[state.name],
                "resumed": resumed,
                "detail": sent,
                "entered_at": entered.isoformat(),
                "table_version": table.version,
                # From level 9 the table says which stays give the slot back (the record step
                # gives it back); before, a person's stay did.
                **({"releases": state.name in rules.releases} if table.version > 8 else {}),
                # A release state that keeps the grant for a while (sy-escalated-slot-grace):
                # the window, only when the table gives one, so other tables replay unchanged.
                **(
                    {"release_after": state.release_after.total_seconds()}
                    if state.release_after is not None
                    else {}
                ),
                # What the move into the state was: `move` gives those it has.
                **dict.fromkeys(("outcome", "default", "action", "decision", "request")),
                **move,
            },
        )
        if state.terminal:
            return {**who, "state": state.name, "transitions": sequence}
        while person_stop:
            # A person's stop on a table with no decision (R9): the item stays where it is,
            # with no owner sent and no limit, until a person acts on it outside the table.
            await ctx.wait_signal(INPUT_SIGNAL, timeout=None)
        declared_limit, default = state.limit, state.default
        assert declared_limit is not None and default is not None
        here: dict[str, Any] = {"from_state": state.name, "from_kind": state.kind}

        if state.decision:
            question = {
                **who,
                "state": origin.name if origin else None,
                "cause": move["cause"],
                **{key: move.get(key) for key in ("outcome", "default", "action", "request")},
                "detail": detail,
            }
            requested = question["cause"] == "request"
            directed = requested
            # Person-only first, always (R9): a question only a person answers (a result marked
            # PERSON_ONLY_MARK, or a PERSON_ONLY outcome) is settled before any table entry,
            # auto-direct, policy or default is read: it goes to a person whatever the table
            # lists. No selection below may precede this branch.
            only_person = not requested and _person_only_question(question)
            # A delivery stop's mandatory person stop (sy-noncode-route: its retries spent, an
            # outcome no one read): a person's, before any policy, default or table answer.
            noncode_stop = not requested and states.noncode_person_stop(table, question)
            only_person = only_person or noncode_stop
            # A question whose outcome the table answers direct itself (`auto-direct`,
            # sy-fix-diff-hold-auto-direct), the first time on the item: one more fix round with
            # the held review's findings, whole, as a person's direct with carry_held hands them.
            # The decision step is not asked (it escalates a fix-diff hold, whatever a policy
            # says): the table answers. Only a table that lists the outcome does, so an item
            # pinned earlier replays alike; a second such question goes to a person.
            # Only on a report read whole (R9: a cut one goes to a person) and only to the fix
            # Job of the review that raised the hold, whatever else the table's direct names.
            # Never where a person must answer whatever answers first: a cause the table may not
            # answer (not-by-table) or always a person's (always-person), or a head the merge
            # gate held.
            auto_fix = _auto_direct_fix(table, origin)
            auto_held = (
                _whole_held_findings(question)
                if not requested
                and not only_person
                and question["outcome"] in state.auto_direct
                and question["outcome"] not in auto_directed
                and question["cause"] not in rules.never_causes[state.name]
                and question["cause"] not in rules.always_person[state.name]
                and question["cause"] != UNAPPROVED
                and state.next.get(DIRECT) == FIX
                and auto_fix is not None
                else None
            )
            # What follows an attempt that ended without progress (`attempt-over`, SY-DEC-049): the
            # table says it, by whether this attempt ended closer than the one before. No policy
            # or default is asked, unless the table itself puts the outcome to a person.
            follows = None
            if (
                tried is not None
                and state.attempt_over is not None
                and question["cause"] == "outcome"
                and question["outcome"] == NOT_CLOSER
                and NOT_CLOSER not in rules.never_outcomes[state.name]
            ):
                follows = tried.follows()
                if follows == "stop":
                    why = f"{detail.get('reason')}; the attempt before ended with"
                    detail = {**detail, "reason": f"{why} {tried.ended_with}"}
                    question = {**question, "detail": detail}
            source: str
            chosen: Any
            if follows is not None and state.attempt_over is not None:
                source, chosen = (
                    "table",
                    {
                        "answer": state.attempt_over[follows],
                        "reverse": "Admit the work again under a new id, with replaces naming this"
                        " one."
                        if follows == "stop"
                        else "Send the item a decision request with a different answer.",
                    },
                )
            elif auto_held:
                source, chosen = (
                    "table",
                    {
                        "answer": DIRECT,
                        "reverse": "Send the item a decision request with a different answer.",
                        "detail": _auto_direct_detail(question, auto_held),
                    },
                )
            else:
                try:
                    reply = await ctx.step(DECIDE_STEP, question)
                except (StepFailed, LimitPassed):
                    reply = None
                candidates: list[tuple[str, Any]] = [
                    ("policy", reply),
                    ("item", item_default),
                    # The loader checked that the table's own default qualifies.
                    ("table", {"answer": default.answer, "reverse": default.reverse}),
                ]
                source, chosen = next(c for c in candidates if _is_answer(c[1], state))
            answer: str = chosen["answer"]
            reverse: str = chosen["reverse"]
            # The question as a repetition compares it: an @ended reply's reason is for the
            # person to read, not a different question (two failures with other messages are
            # the same question asked again).
            asked = [question["state"], question["cause"], question["outcome"]]
            asked.append(_without_ended(detail))
            bounded = rules.bounded  # a version 1 table keeps its rules, so its history replays
            again = (key := [*asked[:3], question["action"]]) in table_answered
            again = again or question["cause"] in rules.never_causes[state.name]
            again = again or question["outcome"] in rules.never_outcomes[state.name]
            escalate = bounded and source == "table" and (again or detail.get("need") == NEED)
            escalate = escalate and follows is None  # the evidence, whatever was answered before
            escalate = escalate and not auto_held  # the table's own direct, given once (only
            # on a cause no rule below gives a person: those are excluded from auto_held above)
            escalate = escalate or question["cause"] in rules.always_person[state.name]  # no policy
            # A head the merge gate held (R9): a person answers, never a policy or the table.
            escalate = escalate or question["cause"] == UNAPPROVED
            # A review result no one could read whole (R9, review-result-lost-on-repack), by
            # whatever outcome name the pinned table takes it: a person answers, never a policy,
            # the item's default or the table, so no fix is sent without the review's findings.
            # A review that held its head (R9: a fix-diff hold, or a result no one read whole)
            # that the table's own direct does not answer (its report is not proven whole, or
            # the item had its one): a person answers, by the table's person route, never by
            # an on-repeat answer that leads elsewhere (a build, say). Asked of the patch only
            # for such a question, so other histories replay as they ran.
            held_question = (
                not requested
                and not auto_held
                and (
                    question["outcome"] in HELD
                    or _asked_detail(question).get("rule") == FIX_DIFF_RULE
                    or _person_only_question(question)
                )
                and ctx.patched(PERSON_STOP_PATCH)
            ) or noncode_stop
            escalate = escalate or (held_question and only_person)
            # A request is a deliberate act, paced by whoever sends it: never a repetition.
            repeats = follows is None and last_decision == [*asked, answer]
            if not requested and (escalate or repeats):
                # The same question, straight after the same answer, would go round again; and
                # the table may not answer this one itself. Wait on a different answer instead.
                assert default.on_repeat is not None
                source, answer = "escalation" if escalate else "repeat", default.on_repeat
                reverse = "Close the need, or send the item a decision with a different answer."
            routed_to = table.states.get(state.next.get(answer, ""))
            if held_question and (routed_to is None or routed_to.owner != PERSON_OWNER):
                # The person route; with none, the on-repeat wait, held for a person below.
                person_answer = _person_answer(state, table) or default.on_repeat or answer
                source, answer = "escalation", person_answer
                reverse = "Close the need, or send the item a decision with a different answer."
                # What a person must answer, as an escalation records it.
                chosen = {"answer": answer, "reverse": reverse, "detail": {"need": NEED}}
                chosen["detail"]["question"] = question
            # A held review a person must answer (held_question: not the table's own direct, not
            # a request) is a person-only stop wherever it leads (the person route, else the
            # on-repeat wait): its stay has no timer and no default (`_hold_for_person`).
            person_hold = held_question
            # The table's own direct stands only as the final answer: one escalated (or turned
            # into a repeat) goes to a person as today, and is not counted as the item's one.
            auto = bool(auto_held) and source == "table" and answer == DIRECT
            if auto:
                auto_directed.add(str(question["outcome"]))
            if answer == default.on_repeat and (bounded or source == "repeat"):
                detail = {"need": NEED, "question": question}  # what a person must answer
            elif isinstance(chosen.get("detail"), Mapping):
                detail = dict(chosen["detail"])
                carry = detail.pop("carry", None)
                carry_held = detail.pop("carry_held", None) is True
                if isinstance(carry, list):  # the findings a person's answer goes on with
                    detail["findings"] = [
                        handed[n] for n in carry if isinstance(n, int) and 0 <= n < len(handed)
                    ]
                elif carry_held and (held_found := _held_review_findings(question)):
                    # A person's direct on a review the fix-diff rule held (the request marks
                    # it, so an answer from before this replays unchanged) goes on with that
                    # review's held findings, whole as the reviewer wrote them (key, kind,
                    # text, anchor): the fix answers each by key, and one of kind security or
                    # data-loss not settled comes back to a person. Without them the fix had
                    # only the person's summary of one instance (12-08, two items each needed
                    # a second person round for a narrower re-raise).
                    detail["findings"] = held_found
                elif "finding" in detail and handed and _asked_outcome(question) == UNKNOWN_NEED:
                    # A need the lane file does not declare stopped the work (G3), perhaps a fix
                    # of a review's findings: a person's words go on with every finding the last
                    # fix was handed, never dropped, so the fix answers each again and a security
                    # or data-loss one not settled comes back to a person. Only a table with a
                    # planning stage asks this, so an item on an older table replays unchanged.
                    detail["findings"] = list(handed)
            if tried is not None and answer == RESTART:
                # A new attempt, whoever asked for it (SY-DEC-049): from the base, on a branch of
                # its own, with nothing of the last one but its findings, which the launcher
                # hands its builds to design for. Its first review is a full one.
                tried = _Attempt(tried)
                given = {k: detail[k] for k in policies.RESTARTS_WITH if k in detail}
                detail = {**given, "restart": True, START_OVER: tried.number}
                if not requested:
                    detail["reason"] = question["detail"].get("reason")
                recorded, last_verdict, reviewed, whole_review = None, None, False, False
                verdict_of.clear()  # an approval was of the earlier attempt's work and spec
                handed, failed_on = [], None  # its rounds stay: the build is told of them
                retries_used.clear()
            if gated and _scope_growth_waived(question, detail, answer, source):
                # A person's waive at a scope-growth stop (sy-scope-waive-carries-to-merge),
                # an admin's too (checked first, so the generic granted waiver below never takes
                # it without the acceptance): the held review approved its head, and only the
                # growth was left unaccepted. That head counts as approved for merging, and the
                # growth reported up to here as accepted (marked on the stay it goes on to), so
                # neither stops it again.
                verdict_of[detail["head"]] = "approved"
                last_verdict = detail["head"]
                detail = {**detail, SCOPE_ACCEPTED: detail["head"]}
            elif gated and _granted_waived_held(question, detail, answer, source):
                # A checked waiver of a held review of a fix's diff (rule fix-diff-review), by a
                # role the policy granted it: that review's verdict counts as an approval of its
                # exact head, and only that.
                verdict_of[detail["head"]] = "approved"
                last_verdict = detail["head"]
            if answer in SETTLING and _asked_outcome(question) == UNKNOWN_NEED:
                settled += [n for n in _asked_needs(question) if n not in settled]
            worked.clear()  # any decision, a person's too, is a new start for the same work
            unchanged.clear()
            # A recheck asks for the checks again, not for new work: held to a new head when its
            # request is marked so (a request recorded before the mark replays as it ran).
            marked = requested and isinstance(question["request"], Mapping)
            marked = marked and question["request"].get(NEW_HEAD) is True
            recheck_of = failed_on if marked and answer == RECHECK else None
            if not requested:
                last_decision = [*asked, answer]
                table_answered += [key] if source == "table" else []
                # A decision starts progress over: the findings seen before it no longer count.
                findings.clear()
            elif source == "policy":
                rounds = 0  # a person's request was granted: the round budget starts again
            target = state.next[answer]
            move = {
                **here,
                "cause": "decision",
                "decision": {
                    "question": question,
                    "answer": answer,
                    "reverse": reverse,
                    "source": source,
                    # Where a person's answer to an unagreed design sends it (SY-DEC-046):
                    # only such an answer's detail names it, so earlier records replay alike.
                    **({"redesign": detail["redesign"]} if "redesign" in detail else {}),
                },
            }
            brings = question["request"].get(BRINGS) if source == "policy" and requested else None
            if answer == RESTART and isinstance(brings, Mapping):
                move[BRINGS] = dict(brings)
            back = origin if origin is not None else table.state(table.initial)
            if target == ASKED:
                # Back to the state of the question a person answers (D3): the one the
                # escalation recorded, else the stay the decision came from. Only a table that
                # names @asked has it, so an item on an older table replays as it ran.
                target = asked_state(table, question)
            elif auto and auto_fix is not None:  # the table's own direct: the review's fix
                target = auto_fix
            elif target == FIX:  # a person's words for the work (D3): never a fix before review
                target = fix_state(table, rules, question, reviewed)
            if target == ORIGIN and requested and interrupted is not None:
                # The request changed nothing: the stay it interrupted carries on.
                resume = interrupted
            interrupted = None
            state = back if target == ORIGIN else table.state(target)
            slotless = origin and (origin.queue or origin.name in rules.releases)
            work = not state.queue and state.owner is not None and state.name not in rules.releases
            if rules.via_queue and slotless and work:
                # It holds no slot (a person's stay gave it back, or none was granted yet): the
                # work waits in the queue for the scheduler's grant.
                # The queue is the initial state, or (G3) the one the planning stage leads to:
                # a table without a planning stage goes to its initial state, as it always did.
                queue = planned_queue(table) or table.state(table.initial)
                then, state = (state.name, detail), queue
            continue

        if inputs.requests and deciders:
            # A request waiting from before: put it to the decision before any work is
            # dispatched for this stay. A stay that was being resumed keeps its place.
            origin = state
            interrupted = (state.name, dispatch, deadline) if resumed else None
            move = {**here, "cause": "request", "request": inputs.requests.pop(0)}
            state = deciders[0]
            continue

        # Evidence of repetition (a repeat-finding limit, to table version 6): the item enters
        # with a finding it entered with before, or once more than its round budget allows.
        repeated, cause, unknown = False, "limit", None
        if (
            not resumed
            and declared_limit.kind == "repeat-finding"
            and isinstance(detail.get("finding"), str)
        ):
            repeated = detail["finding"] in findings
            findings.append(detail["finding"])
            rounds += 1
            if 0 < declared_limit.rounds < rounds:
                repeated, cause = True, "rounds"

        outcome: tuple[str, dict[str, Any]] | None = None
        left = None if deadline is None else deadline - ctx.now()
        call = {
            **who,
            "state": state.name,
            "owner": state.owner,
            "dispatch": dispatch,
            "attempt": attempt[state.name],
            "cause": move["cause"],
            "action": move.get("action"),
            "detail": sent,
            # The planning stage is told the needs a person settled (G3); none: no key.
            **({"settled": list(settled)} if settled and state.owner == PLANNER_OWNER else {}),
            # And the needs a person asked a lane-file change for (add-to-set); none: no key.
            **({"added": list(added)} if added and state.owner == PLANNER_OWNER else {}),
            # And the answers its pinned table's decision takes on unknown-need, which the
            # planner publishes as the question's options; a table that lists none: no key.
            **(
                {"options": list(options)}
                if state.owner == PLANNER_OWNER and (options := _unknown_options(table, state))
                else {}
            ),
            # From version 7 a fix sees the item's earlier rounds; an older call is unchanged.
            **({"history": history} if state.name in rules.history_to else {}),
            # What is left of the stay's limit: work the owner starts need not outlive it.
            "limit_seconds": None if left is None else left.total_seconds(),
            "deadline": None if deadline is None else deadline.isoformat(),
        }
        probing = False
        if held:
            outcome = await _hold_for_person(inputs, state, dispatch)
        elif resumed and state.running is None:
            # The owner was dispatched before the request; its outcome is still awaited.
            outcome = await inputs.next(state, dispatch, deadline)
        elif resumed:
            # A stay with a `running` ceiling is probed on resuming too, so a run in progress
            # still extends it (an item on a table without the key resumes as before).
            probing = True
        elif not repeated:
            try:
                reply = await ctx.step(OWNER_STEP, call, limit=left)
                held_from, held_for = ctx.now(), timedelta(0)
                while drain.is_held(reply):
                    # An operator drain holds the dispatch (sortyard.kernel.drain): the stay
                    # waits for resume, then asks its owner again. The stage timer is paused
                    # until a reply that is not held: the deadline moves on by all the time
                    # held, the owner's asks included, which run with no limit armed (a kernel
                    # slow to serve one is not a limit passing). The call says so (`MOVED`), so
                    # the moved deadline is saved on the run. Only a held reply leads here, and
                    # no release before the drain gave one, so earlier items replay alike.
                    with suppress(TimeoutError):
                        await ctx.wait_signal(drain.RESUME_SIGNAL, timeout=drain.LOOK_AGAIN)
                    if deadline is not None:
                        now = ctx.now()
                        deadline += now - held_from
                        held_for += now - held_from
                        held_from, left = now, deadline - now
                        call = {
                            **call,
                            "limit_seconds": left.total_seconds(),
                            "deadline": deadline.isoformat(),
                            drain.MOVED: held_for.total_seconds(),
                        }
                    reply = await ctx.step(OWNER_STEP, call)
            except (LimitPassed, StepFailed) as error:
                cause = "owner-failed" if isinstance(error, StepFailed) else cause
            else:
                outcome = _outcome(reply)
                if inputs.queue and outcome is not None and outcome[0] == QUEUED_OUTCOME:
                    # The owner enqueued the head as it was dispatched (sy-merge-queue-v3).
                    inputs.queued, outcome = True, None
                answered = detail.get("answered")
                if (
                    outcome is None
                    and isinstance(reply, Mapping)
                    and isinstance(reply.get("gaps"), list)
                    and isinstance(answered, Mapping)
                    and answered.get("answer") == ADDING
                ):
                    # An add-to-set's wait names the gap items it waits on (G3): kept with the
                    # decision, by id. Only the planning stage's wait names them, so an item on
                    # an older table replays unchanged.
                    added += [g for g in reply["gaps"] if isinstance(g, str) and g not in added]
                if outcome is not None and not _takes(ctx, state, outcome):
                    # Not an outcome this state has. Keep it for the record and wait out the
                    # limit for one that is. The owner's `ENDED` (nothing more will come: a
                    # pushed head GitHub will not open a pull request for, say) ends the stay
                    # below, by the route it names, with its reason.
                    cause, unknown, outcome = "unknown-outcome", outcome[0], None
                probing = True
        # The start window (a limit worked out from history, sy-checking-limit-from-history):
        # the head is first probed at the table's own limit, so one no run started for is found
        # out then, as before; one whose run is in progress, or pending, waits for the limit.
        early = None
        if state.start is not None and deadline is not None and began + state.start < deadline:
            early = began + state.start if began + state.start > ctx.now() else None
        while (
            probing
            and outcome is None
            and state.name in rules.probe
            and deadline
            and left
            and left > timedelta(0)
        ):
            # The end of a checking stay: the owner is asked once, as a limit, for what the CI
            # provider's status says (SY-DEP-OUTAGE-WAIT-CI-4). It is asked within the last half
            # STEP_TIMEOUT of the stay, so an unread status leaves the limit where it was; no
            # answer, or one this state has no outcome for, leaves the limit to the default.
            at = early or deadline
            outcome = await inputs.next(
                state,
                dispatch,
                at - min(STEP_TIMEOUT / 2, left if early is None else at - ctx.now()),
            )
            if outcome is None and (rest := at - ctx.now()) > timedelta(0):
                with suppress(LimitPassed, StepFailed):
                    ask = {**call, "cause": LIMIT_STATUS, "action": None}
                    ask["deadline"] = deadline.isoformat()
                    ask["limit_seconds"] = rest.total_seconds()
                    if state.running is not None:
                        # Only a stay with a ceiling is told it may be answered `running`: an
                        # adopted table that has an outcome of that name is asked as before.
                        ask["running"] = True
                    outcome = _outcome(await ctx.step(OWNER_STEP, ask, limit=rest))
                if early is not None:
                    # At the start window only a head's verdict (no run started for it, say)
                    # ends the stay; a run in progress or a pending head waits for the limit.
                    early = None
                    if outcome is not None and not _takes(ctx, state, outcome):
                        outcome = None
                    if outcome is None:
                        left = deadline - ctx.now()
                        continue
                if outcome is not None and outcome[0] == RUNNING and state.running:
                    # A run the provider reports in progress is not late (a table with
                    # `running`, sy-checking-limit-from-history): the stay goes on, a limit at a
                    # time, until it has lasted the ceiling. An item on a table without the key
                    # is answered as before.
                    later = _extended(state, began, deadline, ctx.now())
                    outcome = None
                    if later is not None:
                        deadline, left = later, later - ctx.now()
                        continue
                if outcome is not None and not _takes(ctx, state, outcome):
                    outcome = None
            break
        if outcome is None and probing:
            outcome = await inputs.next(state, dispatch, deadline)
        unprobed = 0
        while (
            outcome is None
            and inputs.queued
            and cause == "limit"
            and state.owner == MERGE_OWNER
            and NO_PROGRESS in state.next
            and deadline is not None
            and state.limit is not None
            and state.limit.duration
        ):
            # A merging stay whose head GitHub's merge queue still holds is not late
            # (sy-merge-queue-v2): at its limit the merge adapter is asked once; `running` (in
            # the queue) extends the stay by one limit, and an outcome it has ends it. Only a
            # table whose merging takes `no-progress` asks, so an item on an older one replays
            # unchanged; and only a workflow started with MERGE_QUEUE, in a stay whose head the
            # adapter said it enqueued (sy-merge-queue-v3): a repository with no queue schedules
            # exactly what the kernel before it scheduled at this limit.
            status = None
            with suppress(LimitPassed, StepFailed):
                ask = {**call, "cause": LIMIT_STATUS, "action": None, "running": True}
                status = _outcome(await ctx.step(OWNER_STEP, ask, limit=STEP_TIMEOUT))
            if status is not None and status[0] in state.next:
                outcome = status
                break
            if status is None or status[0] != RUNNING:
                # The queue's state could not be read (the probe failed, timed out, or had no
                # answer): the stay stays on this read-only path, a limit at a time, and is never
                # left to the limit's default, whose retry would merge or enqueue the head anew
                # (sy-merge-queue-v3). Unread QUEUE_UNREAD limits in a row are a person's.
                unprobed += 1
                if unprobed >= QUEUE_UNREAD:
                    why = (
                        f"the merge queue's state was not read at {unprobed} merging limits in a"
                        " row; the head is not merged or enqueued again"
                    )
                    outcome = (NO_PROGRESS, {"finding": why, "reason": why})
                    break
            else:
                unprobed = 0
            deadline = ctx.now() + state.limit.duration
            outcome = await inputs.next(state, dispatch, deadline)
        ended, timed = None, False
        if outcome is not None and outcome[0] == ENDED:
            # The work ended with nothing this state can use: the stay ends now, by the table's
            # default, as at its limit when only its report was lost (route "retry"), else as an
            # owner that failed.
            route = outcome[1].get("route")
            listed = {k: outcome[1].get(k) for k in ("noticed", RAISED)}
            listed = {k: list(v) for k, v in listed.items() if isinstance(v, list) and v}
            if route == "retry" and listed:
                # What a review noticed that blocks nothing (a plain retry's approval, which is
                # no verdict: sy-plain-retry-fresh-review) is kept on its own run as it closes,
                # as a verify round's notes are, so the findings filer still files it (R9). So
                # is what such a retry raised that blocks (RAISED), for the review after it.
                here["left_detail"] = listed
            ended, outcome = str(outcome[1].get("reason") or "ended")[:500], None
            cause = "limit" if route == "retry" else "owner-failed"
            if route != "retry":  # the table's failure destination: no retry is spent on it
                retries_used[state.name] = FAILED_ROUTE
                if state.name in rules.history_to:  # a round that failed, and why: the next
                    # build or fix is told (sy-build-own-clone-not-dependency: the path to write)
                    failed = {
                        "state": state.name,
                        "outcome": "failed",
                        "reason": ended[: rules.said],
                    }
                    history = [*history, failed][-rules.keep :]
        if (
            outcome is None
            and not state.decision
            and not state.terminal
            and _person_only_stay(detail)
            and ctx.patched(EXPIRY_HOLD_PATCH)
        ):
            # Checked at expiry, not only at entry (R9, review-result-lost-on-repack): a stop for
            # a person-only question whose stay still has a timer (entered before the person's
            # stop was opened timerless, PERSON_STOP_PATCH) takes no default when it passes: the
            # item stays held, with no new timer, until a person answers (`_hold_for_person`).
            # Asked of the patch only for such a stay, so a history that took the default
            # before replays as it ran.
            outcome = await _hold_for_person(inputs, state, dispatch)
        at_limit = detail.get("at_limit") if declared_limit.kind == "by-need" else None
        if outcome is None and cause == "limit" and at_limit in [*state.next]:  # any JSON value
            outcome = (str(at_limit), detail)  # a need that ends at a known time (SY-DEC-017)
            timed = True  # the timer's, not an owner's

        origin = state
        if outcome is not None and outcome[0] == REQUESTED:
            interrupted = (state.name, dispatch, deadline)
            move = {**here, "cause": "request", "request": outcome[1]}
            state = deciders[0]
            continue
        if outcome is None:
            move = {
                **here,
                "cause": cause,
                "outcome": unknown,
                "default": default.text,
                "action": default.action,
                **({ENDED_REASON: ended} if ended is not None else {}),
            }
            state = table.state(_apply_default(state, default, retries_used))
        else:
            retries_used.pop(state.name, None)
            if state.owner == states.DELIVERY_REVIEWER_OWNER and outcome[0] == "revise":
                # A delivery review's second revise (sy-noncode-route) is a person's stop: the
                # draft goes back to its author once, never round again without a person.
                revised += 1
                if revised > 1:
                    why = "a second revise of the deliverable: a person answers"
                    outcome = (
                        outcome[0],
                        {**outcome[1], "reason": why, policies.PERSON_ONLY_MARK: True},
                    )
            # A person-only outcome (R9, review-result-lost-on-repack), read before any route.
            person = _person_only(ctx, outcome)
            if state.name in rules.review and outcome[0] in VERDICTS:
                reviewed = True
                if recorded is None:  # the item's one full review: its findings are the record
                    recorded = list(outcome[1].get("findings") or [])
                else:  # what else it noticed is kept on the reviewing stay's run as it closes
                    blocks = rules.review[state.name]
                    outcome, here["left_detail"] = _verified(recorded, outcome[1], blocks)
                if outcome[1].get("dropped"):  # findings it could not carry: the record is not
                    recorded = None  # whole, so the item's next review is a full one again
            verdict_head = outcome[1].get("head")
            if (
                outcome[0] in VERDICTS
                and (state.name in rules.review or state.owner == REVIEWER_OWNER)
                and isinstance(verdict_head, str)
                and HEAD.fullmatch(verdict_head)
            ):  # the merge gate's record of verdicts by head (R9): the latest supersedes
                verdict_of[verdict_head], last_verdict = outcome[0], verdict_head
            elif (
                (state.name in rules.review or state.owner == REVIEWER_OWNER)
                and (outcome[0] in HELD or person or outcome[1].get("rule") == FIX_DIFF_RULE)
                and isinstance(verdict_head, str)
                and HEAD.fullmatch(verdict_head)
            ):  # a review that held its head (a fix's diff with a security or data-loss finding
                # open, a result not read whole): any earlier approval of it no longer counts;
                # only a fresh approval or a checked, granted waiver of the hold authorizes it
                verdict_of[verdict_head] = HELD_VERDICT
            if tried is not None and state.name in rules.review and outcome[0] in VERDICTS:
                # The evidence after each fix (SY-DEC-049), counted here from the review's
                # findings by the kinds its table says block.
                over = tried.reviewed(outcome[0], outcome[1], rules.review[state.name])
                if over is not None and NOT_CLOSER in state.next:
                    outcome = (NOT_CLOSER, {**outcome[1], "rule": NOT_CLOSER, "reason": over})
            move = {**here, "cause": "outcome", "outcome": outcome[0]}
            if outcome[0] == NO_PROGRESS and state.owner == MERGE_OWNER:
                # An owner that found no progress itself (the merge queue ejected the same head
                # again: sy-merge-queue-v2): the decision's cause is no-progress, a person's.
                move = {**here, "cause": NO_PROGRESS, "outcome": outcome[0]}
            if outcome[0] == UNREVIEWED:
                # Commits the last review did not see (T2): the next review is one of their diff
                # (the merge adapter names the reviewed commit, `since`), a full verdict, never a
                # verify round of the earlier findings; its findings are the record from here.
                recorded = None
            if outcome[0] == "built" and built_resets:
                # A build (a first one, or one after planning again) is reviewed whole, never
                # for its diff since an earlier verdict nor as a verify round (BUILT_RESETS).
                recorded = None
                # Only where the build goes to its review first: on a table that checks first
                # the review after a rebuild keeps its baseline (rule fix-diff-review).
                whole_review = _review_named(table, rules, state)
            elif _reviews(rules, state) and outcome[0] in VERDICTS:
                whole_review = False  # the whole review gave its verdict: reviews go on as before
            if outcome[0] == OUTPUT_UNAVAILABLE and outcome[1].get("fault") == "pipeline":
                # A red head whose output was not read (sy-red-carries-failure): the decision's
                # cause is output-unavailable, which the table puts to a person whatever a
                # policy or the item's default would say, and the CI stay's own run closes
                # saying the fault is the pipeline's, not the change's. Only a table that takes
                # the outcome brings it, so an item on an older table replays unchanged.
                fault = {k: outcome[1][k] for k in ("cause", "fault", "reason") if k in outcome[1]}
                here["left_detail"] = {**fault, "waiting": fault.get("reason")}
                move = {**here, "cause": OUTPUT_UNAVAILABLE, "outcome": outcome[0]}
            stopped = outcome[1].get(PERSON_STOP_CAUSE) if person else None
            if person and isinstance(stopped, str) and outcome[0] != RESULT_UNREADABLE:
                # A result read whole that a person answers by rule (sy-design-routing-narrow: a
                # second unagreed design review, a repeated finding no design is for): its stay's
                # run closes naming why, never as a fault of the pipeline. The transition was
                # made above from `here`: it carries this too, or the run closes naming nothing.
                here["left_detail"] = {"cause": stopped, "waiting": stopped}
                move = {**move, "left_detail": here["left_detail"]}
            elif outcome[0] == RESULT_UNREADABLE or (
                person and outcome[1].get("rule") != FIX_DIFF_RULE
            ):
                # A review whose whole result could not be read from the kept log: the review
                # stay's run closes naming the cause, a fault of the pipeline; the table puts it
                # to a person. Only a table that takes the outcome brings it.
                unread = str(outcome[1].get("reason") or "the whole result could not be read")
                here["left_detail"] = {"reason": unread, "fault": "pipeline", "waiting": unread}
                move = {**here, "cause": "outcome", "outcome": outcome[0]}
            if outcome[0] == UNRELATED and state.owner == EXECUTOR:
                # A fixer answered the failing check unrelated-failure (sy-red-on-base): no fix
                # is tried; one decision carries both outputs, the failed checks' (this stay's
                # detail) and the fixer's (its answer and reason). Only a table that takes the
                # outcome brings it, so an item on an older table replays unchanged.
                carried: dict[str, Any] = {
                    k: detail[k] for k in ("finding", "failed", "output") if k in detail
                }
                outcome = (
                    UNRELATED,
                    {
                        **carried,
                        **outcome[1],
                        CHECK_LOG: logged(detail.get("output")),
                        FIXER_LOG: logged(dict(outcome[1])),
                    },
                )
            stay_detail = detail
            if person:
                # A review result no one could read whole (R9, review-result-lost-on-repack):
                # the person's stop comes before any route the pinned table gives the outcome
                # (a fix straight away included) and before a held grant's work. It goes to the
                # decision, which a person answers (policies.person_only); a table with no
                # decision puts the item in a state the person owns (an ask, whose stay gives
                # the lane slot back: a person withdraws or answers it there). No fixer is ever
                # sent on without the review's findings.
                detail = outcome[1]
                asked_of = deciders[0].name if deciders else _person_state(table)
                if asked_of is None:  # checkDefinition refuses such a table: held in place
                    move = {**move, "cause": PERSON_STOP}
                    person_stop = True
                    continue
                if not deciders:
                    move = {**move, "cause": PERSON_STOP}
                    person_hold = True  # the person's ask: no timer, no default
                after = asked_of
            elif state.queue and then:  # granted: on to the work the decision held
                (after, detail), then = then, None
            else:
                after, detail = state.next[outcome[0]], outcome[1]
                owner_routed = not timed and not state.queue and outcome[0] != REQUESTED
                after, detail, move = _rechecked(
                    table,
                    rules,
                    state,
                    outcome[0],
                    stay_detail,
                    after,
                    detail,
                    move,
                    deciders,
                    routes,
                )
            if tried is not None and state.name in FIX_MODE_STATES:
                # What a review after this says is said after a fix: one that answered, or that
                # stopped with a commit no review saw. One that was interrupted (capacity, a
                # missing dependency) is none, and neither is a build that takes its place.
                ended_at = outcome[1].get("head")
                new = isinstance(ended_at, str) and ended_at != last_verdict
                stopped_at_new = new and outcome[0] in ("stuck", UNRELATED)
                tried.fixed = tried.fixed or outcome[0] in FIX_ANSWERED or stopped_at_new
            if outcome[0] in rules.rounds:  # a round ended: its head, and a stuck's reason
                kept = {
                    key: _cut(str(detail[key]), bound)
                    for key, bound in (("head", 64), ("reason", rules.said))
                    if key in detail and (key != "head" or HEAD.fullmatch(str(detail[key])))
                }
                entry = {"state": state.name, "outcome": outcome[0], **kept}
                if history and "head" in history[-1]:
                    entry["start"] = history[-1]["head"]  # the head this round began from
                history = [*history, entry][-rules.keep :]
            elif history and "finding" in detail and "finding" not in history[-1]:
                # What failed after the round: a check's output, or a review's findings.
                output = detail.get("output")
                said = _cut(str(output), rules.said) if output else _findings_said(detail, history)
                found = _cut(str(detail["finding"]), rules.said)
                history[-1] |= {"finding": found, "output": said}
            head, finding = detail.get("head"), detail.get("finding")
            # An outcome that left this head as it was, for a state. An unrelated-failure answer
            # the worker says it pushed a commit beside (`pushed`, its own push evidence, never a
            # head that moved) is new work, not unchanged (sy-unrelated-failure-base-merge-
            # progress, CASE 3). A recorded result without it replays as it did.
            pushed = (
                outcome[0] == UNRELATED and head is not None and outcome[1].get("pushed") == head
            )
            if isinstance(head, str) and not pushed:
                unchanged |= {
                    (to, head) for to, by in rules.unchanged_by.items() if outcome[0] in by
                }
            if state.owner == CI_OWNER or state.name in rules.probe:  # a check's outcome
                # It failed when it sends the item to a fix (a red head: red on the base,
                # unread output and the rest are not a failure a fix is for).
                fails = isinstance(head, str) and table.state(after).owner == EXECUTOR
                if fails and head == recheck_of:
                    # A recheck with no new head since the last failed check: the same head
                    # fails again, whatever check fails. Not a fix round of the old failure:
                    # version 8's no-progress decision, which a person answers.
                    why = (
                        f"no new head: a recheck was asked, but head {head} is the one the last"
                        f" check failed on; {after} again would fix that head again"
                    )
                    detail, move = {**detail, "reason": why}, {**move, "cause": NO_PROGRESS}
                    after = deciders[0].name
                if fails or (isinstance(head, str) and head != failed_on):
                    failed_on = head if fails else None  # a new head is not the failed one
                if table.state(after).owner not in (CI_OWNER, NEED_OWNER):
                    recheck_of = None  # on to other work: the hold ends (a wait keeps it)
            done = (after, str(head), None if finding is None else str(finding))
            if after in rules.progress and isinstance(head, str):
                # No progress (version 8): this work was done on this head since the last
                # decision, or a fix already left this head unchanged. Not dispatched again.
                # A head that is only merges of the base on top of a head left unchanged (a
                # branch update) is that head: no new work, so no fix again on it.
                was = [h for h in _base_merged_from(detail) if (after, h) in unchanged]
                if done in worked or (after, head) in unchanged or was:
                    said = "" if finding is None else f" with the finding {done[2]}"
                    on = f" ({head} only merges the base into {was[0]})" if was else ""
                    why = f"no progress: {after} again on head {head}{on}{said}, nothing changed"
                    detail, move = {**detail, "reason": why}, {**move, "cause": NO_PROGRESS}
                    after = deciders[0].name
                worked.add(done)
            state = table.state(after)
            if not state.decision:
                last_decision = None
