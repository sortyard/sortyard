"""Acceptance (SY-V3-STATE-TABLE): one generic workflow runs the state table.

The workflow, the state table and the engine are real (the engine's test server, on its test
clock). The owners, the decision service and the recorder are fakes: plain functions that
answer from a script and keep what they were called with. No test waits a fixed time: limits
pass because the test clock is advanced.
"""

from __future__ import annotations

import asyncio
import functools
import json
import operator
import pathlib
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

import pytest

from sortyard.engine import Engine, Recorded, Registry, WorkflowNotFound
from sortyard.engine.testing import TestClock, local_engine, time_skipping_engine
from sortyard.kernel import item as current_item
from sortyard.kernel import policy
from sortyard.kernel.item import (
    APPROVED,
    ENDED,
    INPUT_SIGNAL,
    register,
    send_outcome,
    send_request,
    start_item,
)
from sortyard.kernel.ledger import lifecycle_kind
from sortyard.kernel.preflight import CAPACITY_MARGIN, capacity_wait
from sortyard.kernel.states import StateTable, load, shipped, shipped_text, to_record
from sortyard.lane.jobs import BRIEF_KEY
from sortyard.lane.worker import job_name
from tests import item_v1, item_v2, item_v2_capacity, item_v3, item_v6
from tests import test_lane_worker as lane
from tests.old_tables import old_table
from tests.pg import requires_postgres
from tests.verify_table import verify_table, verify_table_text

DEADLINE = 60.0
T = TypeVar("T")
Reply = Mapping[str, Any] | None

# What every owner answers when nothing goes wrong, by state.
HAPPY: dict[str, Reply] = {
    "admitted": {"outcome": "dispatched"},
    "planning": {"outcome": "ready"},  # the planning stage (G3), on the shipped table
    "preflight": {"outcome": "ready"},
    "building": {"outcome": "built"},
    "checking": {"outcome": "green"},
    "checking-after-fix": {"outcome": "green"},  # the one-pass workflow (SY-DEC-043)
    "fixing-checks": {"outcome": "fixed"},
    "reviewing": {"outcome": "approved"},
    "fixing": {"outcome": "fixed"},
    "merging": {"outcome": "merged"},
    # "waiting" has no entry: the need's owner takes the wait and reports when the need closes.
}
SILENT: Reply = None  # the owner took the work; its outcome will arrive as an input
# The table before SY-DEC-024, on which every reviewing stay is a full review: the rules of
# review churn (repeat-finding, round budget) are shown on it with a new finding per review.
V3_TABLE = old_table((pathlib.Path(__file__).parent / "item_states_v3.toml").read_text())
# The table before SY-DEC-034, whose fixing still counts rounds (repeat-finding, round budget).
V6_TABLE = old_table((pathlib.Path(__file__).parent / "item_states_v6.toml").read_text())


@dataclass
class Fakes:
    """Scripted owners, a scripted decision service and a recorder that keeps every event.

    `script[state]` (or `script["ITEM/state"]` for one item) is the list of replies the
    state's owner gives, one per call; when it runs out (or a state has none) the owner gives
    the happy reply.
    """

    script: dict[str, list[Reply]] = field(default_factory=dict)
    decisions: list[Any] = field(default_factory=list)
    calls: list[Mapping[str, Any]] = field(default_factory=list)
    questions: list[Mapping[str, Any]] = field(default_factory=list)
    events: list[Mapping[str, Any]] = field(default_factory=list)

    def owner(self, call: Mapping[str, Any]) -> Reply:
        self.calls.append(call)
        scripted = self.script.get(f"{call['item']}/{call['state']}") or self.script.get(
            call["state"], []
        )
        return scripted.pop(0) if scripted else HAPPY.get(call["state"])

    def decide(self, question: Mapping[str, Any]) -> Reply:
        self.questions.append(question)
        answer = self.decisions.pop(0) if self.decisions else None
        if isinstance(answer, Exception):
            raise answer
        reply: Reply = answer
        return reply

    def record(self, event: Mapping[str, Any]) -> None:
        self.events.append(event)

    def states(self) -> list[str]:
        return [event["state"] for event in self.events]

    def calls_for(self, state: str) -> list[Mapping[str, Any]]:
        return [call for call in self.calls if call["state"] == state]


@dataclass
class Kernel:
    engine: Engine
    clock: TestClock
    fakes: Fakes

    async def start(self, item: str = "ITEM-1", **options: Any) -> str:
        return await start_item(
            self.engine, item, tenant="acme", **{"table": verify_table(), **options}
        )

    async def result(self, identifier: str) -> Any:
        return await asyncio.wait_for(self.engine.result(identifier), DEADLINE)

    async def idle_in(self, identifier: str, state: str) -> Recorded:
        """Wait until the item is waiting in `state`, and return what the engine recorded. The
        item's own last state: another item's events may come after it."""
        item = identifier.split(":", 3)[3]

        async def read() -> tuple[Recorded, list[str]]:
            mine = [event["state"] for event in self.fakes.events if event["item"] == item]
            return await self.engine.recorded(identifier), mine

        recorded, _ = await until(
            read, lambda seen: seen[0].idle and seen[1][-1:] == [state], f"the wait in {state}"
        )
        return recorded


async def until(read: Callable[[], Awaitable[T]], accept: Callable[[T], bool], what: str) -> T:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + DEADLINE
    while True:
        value = await read()
        if accept(value):
            return value
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}; last read: {value!r}")
        await asyncio.sleep(0.02)


@asynccontextmanager
async def kernel(fakes: Fakes, table: StateTable | None = None) -> AsyncIterator[Kernel]:
    states = (table or verify_table()).states.values()
    owners = {state.owner: fakes.owner for state in states if state.owner is not None}
    registry = Registry()
    register(
        registry,
        owners=owners,
        decide=fakes.decide,
        record=fakes.record,
        table=table or verify_table(),
    )
    async with time_skipping_engine() as skipping:
        worker = asyncio.create_task(skipping.engine.run_worker(registry))
        try:
            yield Kernel(skipping.engine, skipping.clock, fakes)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


def one_timer(recorded: Recorded, limit: timedelta) -> None:
    """The item waits on exactly one durable timer: what is left of the state's limit."""
    assert len(recorded.pending_timers) == 1, recorded
    assert limit - timedelta(seconds=DEADLINE) < recorded.pending_timers[0] <= limit, recorded


def test_an_item_passes_admitted_to_merged_through_fake_owner_steps() -> None:
    """An item passes admitted to merged through fake owner steps."""
    # The executor takes the build and reports back later, as a webhook would; every other
    # owner answers at once.
    fakes = Fakes(script={"building": [SILENT]})

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            building = await k.idle_in(identifier, "building")
            one_timer(building, timedelta(hours=1))  # the medium risk tier's limit
            # An outcome for a state the item is not in changes nothing, and neither does a
            # late one from an earlier dispatch of this state.
            await send_outcome(k.engine, identifier, state="checking", outcome="green")
            await send_outcome(
                k.engine, identifier, state="building", outcome="no-change", dispatch=1
            )
            # Nor do inputs that say nothing the workflow understands, or an outcome the
            # state does not have.
            await k.engine.signal(
                identifier, INPUT_SIGNAL, {"kind": "outcome", "state": "building"}
            )
            await k.engine.signal(identifier, INPUT_SIGNAL, ["not", "a", "mapping"])
            await send_outcome(k.engine, identifier, state="building", outcome="exploded")
            late = await until(
                lambda: k.engine.recorded(identifier),
                lambda r: r.idle and len(r.signals) == 5,
                "the stray inputs read",
            )
            assert late.defect is None
            one_timer(late, timedelta(hours=1))
            assert fakes.states()[-1] == "building"
            await send_outcome(k.engine, identifier, state="building", outcome="built")
            return await k.result(identifier)

    result = asyncio.run(scenario())
    order = ["admitted", "preflight", "building", "checking", "reviewing", "merging", "merged"]
    assert result == {"item": "ITEM-1", "tenant": "acme", "state": "merged", "transitions": 7}
    assert fakes.states() == order
    assert [event["sequence"] for event in fakes.events] == [1, 2, 3, 4, 5, 6, 7]
    assert [event["from_state"] for event in fakes.events] == [None, *order[:-1]]
    assert [event["cause"] for event in fakes.events] == ["start"] + ["outcome"] * 6
    assert [event["outcome"] for event in fakes.events[1:]] == [
        "dispatched",
        "ready",
        "built",
        "green",
        "approved",
        "merged",
    ]
    # Every event names the state's owner, limit and reason, as the table declares them.
    table = verify_table()
    for event in fakes.events:
        state = table.state(event["state"])
        assert event["item"] == "ITEM-1" and event["tenant"] == "acme"
        assert event["owner"] == state.owner
        assert event["limit"] == (state.limit.text if state.limit else None)
        assert event["reason"] == state.reason
        assert event["entered_at"]
    # Each owner was called once, by the name the table gives the state.
    assert [(call["state"], call["owner"], call["attempt"]) for call in fakes.calls] == [
        (name, table.state(name).owner, 1) for name in order[:-1]
    ]
    # The owner is told which stay it is dispatched for: the transition's sequence.
    assert [call["dispatch"] for call in fakes.calls] == [1, 2, 3, 4, 5, 6]
    building = fakes.events[2]
    assert (building["state_kind"], building["from_kind"]) == ("work", "work")
    assert building["limit_seconds"] == 3600 and building["attempt"] == 1
    assert building["deadline"] > building["entered_at"]
    assert fakes.events[0]["limit_seconds"] is None and fakes.events[0]["deadline"] is None
    assert fakes.questions == []


def test_an_owner_is_told_what_is_left_of_the_stays_limit() -> None:
    """An owner call carries limit_seconds: what is left of the stay's limit, or nothing for a
    state with no limit."""
    fakes = Fakes(script={"building": [SILENT]})

    async def scenario() -> None:
        async with kernel(fakes) as k:
            identifier = await k.start()
            one_timer(await k.idle_in(identifier, "building"), timedelta(hours=1))

    asyncio.run(scenario())
    (build,) = fakes.calls_for("building")
    assert 3600 - DEADLINE < build["limit_seconds"] <= 3600  # medium risk tier: one hour
    (queued,) = fakes.calls_for("admitted")
    assert queued["limit_seconds"] is None
    (preflight,) = fakes.calls_for("preflight")
    assert 300 - DEADLINE < preflight["limit_seconds"] <= 300


def test_a_limit_that_passes_applies_the_declared_default_and_records_it() -> None:
    """A limit that passes applies the declared default and records it."""
    # The reviewer takes the review twice and never reports. The checks, later, never report.
    fakes = Fakes(script={"reviewing": [SILENT, SILENT], "checking": [None, *[SILENT] * 4]})
    fakes.script["checking"][0] = HAPPY["checking"]
    half_hour, ten_minutes = timedelta(minutes=30), timedelta(minutes=10)

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            # reviewing: 30 minutes, then "dispatch the reviewer again" (twice at most).
            one_timer(await k.idle_in(identifier, "reviewing"), half_hour)
            assert len(fakes.calls_for("reviewing")) == 1
            await k.clock.advance(half_hour - timedelta(minutes=2))
            still = await k.idle_in(identifier, "reviewing")
            assert len(still.pending_timers) == 1 and len(fakes.calls_for("reviewing")) == 1
            await k.clock.advance(timedelta(minutes=2))
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("reviewing")),
                lambda calls: len(calls) == 2,
                "the reviewer dispatched again",
            )
            one_timer(await k.idle_in(identifier, "reviewing"), half_hour)  # a fresh limit
            # The second review finds something; the fix sends the item back to checking,
            # where the checks now stay silent: 10 minutes, one rerun, then a decision.
            await send_outcome(k.engine, identifier, state="reviewing", outcome="findings")
            one_timer(await k.idle_in(identifier, "checking"), ten_minutes)
            await k.clock.advance(ten_minutes)
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("checking")),
                lambda calls: len(calls) == 4,  # the limit's status read, then the rerun
                "the checks rerun",
            )
            one_timer(await k.idle_in(identifier, "checking"), ten_minutes)
            await k.clock.advance(ten_minutes)
            # The decision (table default: resume) sends it back to checking, which is green.
            return await k.result(identifier)

    result = asyncio.run(scenario())
    assert result["state"] == "merged"
    defaults = [
        (e["from_state"], e["state"], e["cause"], e["default"], e["action"])
        for e in fakes.events
        if e["cause"] == "limit"
    ]
    assert defaults == [
        (
            "reviewing",
            "reviewing",
            "limit",
            "retry 2, then decision (review-failed)",
            "review-failed",
        ),
        ("checking", "checking", "limit", "retry 1, then decision (rerun-checks)", "rerun-checks"),
        ("checking", "decision", "limit", "retry 1, then decision (rerun-checks)", "rerun-checks"),
    ]
    # The owner dispatched after a default is told the attempt and the default's action.
    assert [call["attempt"] for call in fakes.calls_for("reviewing")] == [1, 2, 3]
    assert [(c["attempt"], c["cause"], c["action"]) for c in fakes.calls_for("checking")] == [
        (1, "outcome", None),
        (2, "outcome", None),
        (2, "limit-status", None),  # a checking limit asks the owner once more
        (3, "limit", "rerun-checks"),
        (3, "limit-status", None),
        (4, "decision", None),
    ]
    assert fakes.states() == [
        *["admitted", "preflight", "building", "checking"],
        *["reviewing", "reviewing", "fixing", "checking", "checking", "decision", "checking"],
        *["reviewing", "merging", "merged"],
    ]


def test_a_checking_limit_that_reads_an_outage_waits_on_the_need_and_resumes_checking() -> None:
    """At a checking limit the owner is asked once more (cause limit-status); its
    dependency-unavailable goes to waiting, and the need's operational outcome to a fresh
    checking stay, with no decision and no retry spent."""
    outage = {"outcome": "dependency-unavailable", "detail": {"need": "dependency:github-actions"}}
    fakes = Fakes(script={"checking": [SILENT, outage], "waiting": [{"outcome": "operational"}]})
    ten_minutes = timedelta(minutes=10)

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            one_timer(await k.idle_in(identifier, "checking"), ten_minutes)
            await k.clock.advance(ten_minutes)
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    assert [c["cause"] for c in fakes.calls_for("checking")] == [
        "outcome",
        "limit-status",
        "outcome",
    ]
    assert fakes.states() == [
        *["admitted", "preflight", "building", "checking", "waiting", "checking"],
        *["reviewing", "merging", "merged"],
    ]
    assert not fakes.questions


def test_a_decision_state_returns_an_answer_in_the_same_pass_with_the_reversal_recorded() -> None:
    """A decision state returns an answer in the same pass with the reversal recorded."""
    no_change: Reply = {"outcome": "no-change", "detail": {"note": "nothing to build"}}
    items = ["POLICY", "NO-POLICY", "NO-REVERSAL", "POLICY-DOWN", "NO-DEFAULT"]
    fakes = Fakes(script={f"{item}/building": [no_change] for item in items})
    policy = {"answer": "rebuild", "reverse": "Reopen the item with the earlier spec."}
    # One decision per item, in order: policy answers; policy has no answer; policy answers
    # without saying how to reverse it; the policy service is down; and no answer anywhere.
    fakes.decisions = [policy, None, {"answer": "rebuild"}, RuntimeError("policy down"), None]
    item_default = {"answer": "wait", "reverse": "Close the need by hand."}

    async def scenario() -> list[Recorded]:
        recorded = []
        async with kernel(fakes) as k:
            for item in items:
                own = None if item in ("POLICY", "NO-DEFAULT") else item_default
                identifier = await k.start(item, decision_default=own)
                if own is not None:
                    # The item's own answer was "wait": close the need and let it carry on.
                    await k.idle_in(identifier, "waiting")
                    await send_outcome(k.engine, identifier, state="waiting", outcome="closed")
                await k.result(identifier)
                recorded.append(await k.engine.recorded(identifier))
        return recorded

    recorded = asyncio.run(scenario())
    decided = [event for event in fakes.events if event["cause"] == "decision"]
    table_reverse = "Send the item a decision request with a different answer."
    assert [
        (
            e["item"],
            e["state"],
            e["decision"]["answer"],
            e["decision"]["reverse"],
            e["decision"]["source"],
        )
        for e in decided
    ] == [
        ("POLICY", "building", "rebuild", policy["reverse"], "policy"),
        ("NO-POLICY", "waiting", "wait", item_default["reverse"], "item"),
        ("NO-REVERSAL", "waiting", "wait", item_default["reverse"], "item"),
        ("POLICY-DOWN", "waiting", "wait", item_default["reverse"], "item"),
        # "resume" sends the item back to the state that asked.
        ("NO-DEFAULT", "building", "resume", table_reverse, "table"),
    ]
    for event in decided:
        # The question is recorded with the answer: which state asked, and why.
        question = event["decision"]["question"]
        assert question["state"] == "building" and question["cause"] == "outcome"
        assert question["outcome"] == "no-change"
        assert question["detail"] == {"note": "nothing to build"}
    assert len(fakes.questions) == 5  # asked once per decision, never retried
    # Same pass: the decision's answer is the very next event, and the items with no "wait"
    # answer finished without a timer firing or an input arriving.
    for item in items:
        events = [event for event in fakes.events if event["item"] == item]
        asked = next(index for index, event in enumerate(events) if event["state"] == "decision")
        assert events[asked + 1]["cause"] == "decision"
        assert events[asked + 1]["sequence"] == events[asked]["sequence"] + 1
    assert recorded[0].signals == () and recorded[4].signals == ()


def test_fixing_passes_its_limit_when_the_same_finding_comes_back() -> None:
    finding: Reply = {"outcome": "findings", "detail": {"finding": "F-1: missing null check"}}
    other: Reply = {"outcome": "findings", "detail": {"finding": "F-2: unbounded retry"}}
    conflict: Reply = {"outcome": "conflict"}
    red: Reply = {"outcome": "red"}
    # After the three reviews: a merge conflict and two red checks, none naming a finding.
    fakes = Fakes(
        script={
            "reviewing": [finding, other, finding],
            "merging": [conflict],
            "checking": [None, None, None, None, red, red],
        }
    )
    fakes.script["checking"][:4] = [HAPPY["checking"]] * 4

    async def scenario() -> Any:
        async with kernel(fakes, V3_TABLE) as k:
            return await k.result(await k.start(table=V3_TABLE))

    assert asyncio.run(scenario())["state"] == "merged"
    # F-1, then F-2 (a different finding: progress), then F-1 again: the limit passes, the
    # executor is not dispatched for it, and the decision gets the default's action.
    into_fixing = [e for e in fakes.events if e["from_state"] in ("reviewing", "fixing")]
    assert [(e["from_state"], e["state"], e["cause"], e["action"]) for e in into_fixing[:8]] == [
        ("reviewing", "fixing", "outcome", None),
        ("fixing", "checking", "outcome", None),
        ("reviewing", "fixing", "outcome", None),
        ("fixing", "checking", "outcome", None),
        ("reviewing", "fixing", "outcome", None),
        ("fixing", "decision", "limit", "narrow-or-split"),
        ("fixing", "checking", "outcome", None),
        ("reviewing", "merging", "outcome", None),
    ]
    # The decision (resume) starts progress over, so the executor is dispatched a third time.
    assert [call["attempt"] for call in fakes.calls_for("fixing")][:3] == [1, 2, 4]
    assert len(fakes.questions) == 1
    assert fakes.questions[0]["state"] == "fixing"
    assert fakes.questions[0]["action"] == "narrow-or-split"
    # Entering fixing without a named finding is no evidence of repetition: the conflict and
    # the two red checks each dispatch the executor, and F-1 from long before is not held
    # against them.
    assert [call["detail"] for call in fakes.calls_for("fixing")[3:]] == [{}, {}, {}]
    assert [call["attempt"] for call in fakes.calls_for("fixing")] == [1, 2, 4, 5, 6, 7]


def test_an_outcome_delivered_twice_is_not_applied_to_the_next_stay() -> None:
    fakes = Fakes(script={"reviewing": [SILENT, SILENT]})
    finding = {"finding": "F-1: missing null check"}

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "reviewing")
            # The reviewer's webhook fires twice.
            for _ in range(2):
                await send_outcome(
                    k.engine, identifier, state="reviewing", outcome="findings", detail=finding
                )

            # The fix goes through and the item is back in review, waiting: the second copy
            # was dropped, not taken as this review's verdict.
            def second_review(recorded: Recorded) -> bool:
                return recorded.idle and len(fakes.calls_for("reviewing")) == 2

            await until(lambda: k.engine.recorded(identifier), second_review, "the second review")
            assert fakes.states().count("fixing") == 1 and fakes.questions == []
            await send_outcome(k.engine, identifier, state="reviewing", outcome="approved")
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    assert fakes.states().count("fixing") == 1 and fakes.questions == []


def test_a_request_goes_to_the_decision_and_the_stay_it_interrupted_carries_on() -> None:
    fakes = Fakes(script={"building": [SILENT]})
    by = {"kind": "operator", "id": "op-1"}
    # The decision service grants the first request and has no answer for the second (the
    # table's default, resume, applies). Both leave the item where it was.
    fakes.decisions = [{"answer": "resume", "reverse": "Ask again."}, None]

    async def ask(k: Kernel, identifier: str, request_id: str) -> None:
        await send_request(
            k.engine,
            identifier,
            request_id=request_id,
            answer="resume",
            reason="look again",
            by=by,
        )

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "building")
            # Two requests, one of them delivered twice, then the build's own report: all
            # before the workflow has dealt with the first.
            await ask(k, identifier, "req-1")
            await ask(k, identifier, "req-1")
            await ask(k, identifier, "req-2")
            await send_outcome(k.engine, identifier, state="building", outcome="built", dispatch=3)
            # A request the workflow cannot read is passed over like any other stray input.
            await k.engine.signal(identifier, INPUT_SIGNAL, {"kind": "request", "request": 7})
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    # Each request was put to the decision once, with the state it interrupted.
    assert [(q["cause"], q["state"], q["request"]["id"]) for q in fakes.questions] == [
        ("request", "building", "req-1"),
        ("request", "building", "req-2"),
    ]
    asked = [event for event in fakes.events if event["cause"] == "request"]
    assert [(e["from_state"], e["state"], e["request"]["by"]) for e in asked] == [
        ("building", "decision", by),
        ("building", "decision", by),
    ]
    answers = [e["decision"] for e in fakes.events if e["cause"] == "decision"]
    assert [(d["answer"], d["source"]) for d in answers] == [
        ("resume", "policy"),
        ("resume", "table"),
    ]
    # The stay carried on: the executor was dispatched once, the stay kept its dispatch number
    # and its deadline, and the build's report that arrived in between was not lost.
    assert len(fakes.calls_for("building")) == 1
    stays = [event for event in fakes.events if event["state"] == "building"]
    assert [(e["resumed"], e["dispatch"], e["attempt"]) for e in stays] == [
        (False, 3, 1),
        (True, 3, 1),
        (True, 3, 1),
    ]
    assert len({event["deadline"] for event in stays}) == 1
    assert fakes.states()[-5:] == ["building", "checking", "reviewing", "merging", "merged"]


def test_a_request_that_asks_for_a_move_is_granted_by_the_decision_not_by_the_sender() -> None:
    fakes = Fakes(script={"building": [SILENT]})
    # The decision service grants "wait" for the first request, and nothing for the second:
    # an answer the table does not have is never taken from the request itself.
    fakes.decisions = [{"answer": "wait", "reverse": "Close the need."}, None]
    by = {"kind": "operator", "id": "op-1"}

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "building")
            await send_request(
                k.engine, identifier, request_id="req-1", answer="wait", reason="frozen", by=by
            )
            await k.idle_in(identifier, "waiting")
            await send_request(
                k.engine, identifier, request_id="req-2", answer="merged", reason="skip it", by=by
            )
            await until(
                lambda: asyncio.sleep(0, fakes.questions), lambda q: len(q) == 2, "two decisions"
            )
            await k.idle_in(identifier, "waiting")
            await send_outcome(k.engine, identifier, state="waiting", outcome="closed")
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    answers = [e["decision"] for e in fakes.events if e["cause"] == "decision"]
    assert [(d["answer"], d["source"]) for d in answers] == [
        ("wait", "policy"),
        ("resume", "table"),
    ]
    # The wait the second request interrupted carried on: the need's owner was called once.
    assert len(fakes.calls_for("waiting")) == 1


def test_a_new_state_is_added_by_editing_only_the_data_file() -> None:
    text = verify_table_text().replace(
        'next = { built = "checking", no-change = "decision", capacity = "waiting", '
        'unrunnable = "decision" }',
        'next = { built = "linting", no-change = "decision", capacity = "waiting", '
        'unrunnable = "decision" }',
    )
    assert "linting" in text
    text += """
[states.linting]
owner = "ci-adapter"
limit = "5m"
default = { to = "decision" }
reason = "checks-running"
next = { linted = "checking" }
"""
    table = load(text)
    fakes = Fakes(script={"linting": [{"outcome": "linted"}]})

    async def scenario() -> Any:
        async with kernel(fakes, table) as k:
            return await k.result(await k.start(table=table))

    assert asyncio.run(scenario())["state"] == "merged"
    assert fakes.states() == [
        *["admitted", "preflight", "building", "linting", "checking"],
        *["reviewing", "merging", "merged"],
    ]
    linting = next(event for event in fakes.events if event["state"] == "linting")
    assert (linting["owner"], linting["limit"], linting["reason"]) == (
        "ci-adapter",
        "5m",
        "checks-running",
    )


def test_a_wait_on_a_need_takes_the_needs_limit() -> None:
    gap: Reply = {"outcome": "gap", "detail": {"need": "secret:deploy-key", "limit": "2h"}}
    silent_gap: Reply = {"outcome": "gap", "detail": {"need": "runner:pool-a"}}
    absurd: Reply = {"outcome": "gap", "detail": {"need": "x", "limit": "99999999999d"}}
    fakes = Fakes(script={"preflight": [gap, silent_gap, absurd]})

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            # The need set two hours.
            one_timer(await k.idle_in(identifier, "waiting"), timedelta(hours=2))
            await send_outcome(k.engine, identifier, state="waiting", outcome="closed")
            # The second need set nothing: the table's "otherwise" applies. When it passes the
            # default is a decision, whose default answer resumes the wait.
            one_timer(await k.idle_in(identifier, "waiting"), timedelta(hours=24))
            await k.clock.advance(timedelta(hours=24))
            await until(
                lambda: asyncio.sleep(0, fakes.questions), lambda q: len(q) == 1, "the decision"
            )
            one_timer(await k.idle_in(identifier, "waiting"), timedelta(hours=24))
            await send_outcome(k.engine, identifier, state="waiting", outcome="closed")
            # The third need set a limit no clock can hold: "otherwise" applies again.
            one_timer(await k.idle_in(identifier, "waiting"), timedelta(hours=24))
            await send_outcome(k.engine, identifier, state="waiting", outcome="closed")
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    assert [call["detail"].get("need") for call in fakes.calls_for("waiting")] == [
        "secret:deploy-key",
        "runner:pool-a",
        "runner:pool-a",
        "x",
    ]
    assert fakes.questions[0]["state"] == "waiting" and fakes.questions[0]["cause"] == "limit"
    waits = [event for event in fakes.events if event["state"] == "waiting"]
    assert [event["limit_seconds"] for event in waits] == [7200, 86400, 86400, 86400]
    assert all(event["state_kind"] == "need" for event in waits)


@pytest.mark.parametrize("state", ["building", "fixing", "reviewing"])
def test_a_capacity_outcome_waits_on_model_capacity_until_the_reset_then_returns_to_preflight_with_no_decision(  # noqa: E501
    state: str,
) -> None:
    """SY-V3-MODEL-CAPACITY-WAIT: the worker's model account is out of capacity. In any state an
    executor or a reviewer works in, the item waits on model-capacity for exactly the need's
    limit (the reset and a margin), then goes back to preflight and is dispatched again: no
    decision, no retry spent, no repeat-wait."""
    wait = timedelta(seconds=7200 + CAPACITY_MARGIN)
    hour = timedelta(hours=1)
    findings: Reply = {"outcome": "findings", "detail": {"finding": "f"}}
    script: dict[str, list[Reply]] = {state: [None]}  # the capacity reply, set by the clock
    if state == "fixing":
        script["reviewing"] = [findings]
    if state == "building":  # then silent twice: the build's own retry is still there
        script["building"] += [SILENT, SILENT]
    fakes = Fakes(script=script)
    reset = ""

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            nonlocal reset
            now = (await k.clock.now()).timestamp()
            reset = datetime.fromtimestamp(now + 7200, UTC).isoformat()
            capacity = {"outcome": "capacity", "detail": {"head": "h", **capacity_wait(reset, now)}}
            fakes.script[state][0] = capacity
            identifier = await k.start()
            one_timer(await k.idle_in(identifier, "waiting"), wait)
            await k.clock.advance(wait - timedelta(minutes=1))
            still = await k.idle_in(identifier, "waiting")
            assert len(still.pending_timers) == 1 and fakes.questions == []
            await k.clock.advance(timedelta(minutes=1))  # the reset and the margin have passed
            if state == "building":
                one_timer(await k.idle_in(identifier, "building"), hour)
                await k.clock.advance(hour)
                await until(
                    lambda: asyncio.sleep(0, fakes.calls_for("building")),
                    lambda calls: len(calls) == 3,
                    "the build retried",
                )
                one_timer(await k.idle_in(identifier, "building"), hour)
                await k.clock.advance(hour)
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    states = fakes.states()
    at = states.index("waiting")
    assert states[at - 1] == state and states[at + 1 : at + 3] == ["preflight", "building"]
    assert states.count("waiting") == 1
    parked, back = fakes.events[at], fakes.events[at + 1]
    assert (parked["cause"], parked["outcome"], parked["state_kind"]) == (
        "outcome",
        "capacity",
        "need",
    )
    assert wait.total_seconds() - 60 < parked["limit_seconds"] <= wait.total_seconds()
    assert parked["detail"]["need"] == "model-capacity" and parked["detail"]["reset"] == reset
    assert (back["cause"], back["outcome"], back["default"]) == ("outcome", "closed", None)
    (waited,) = fakes.calls_for("waiting")
    assert waited["detail"]["need"] == "model-capacity"
    if state == "building":
        # After the wait the build had its retry: a limit, a retry, a limit, then a decision.
        limits = [(e["from_state"], e["state"]) for e in fakes.events if e["cause"] == "limit"]
        assert limits == [("building", "building"), ("building", "decision")]
        assert [q["cause"] for q in fakes.questions] == ["limit"]
    else:
        assert fakes.questions == []
        assert all(event["cause"] != "limit" for event in fakes.events)


def test_a_capacity_wait_ends_at_its_absolute_end_however_late_the_outcome_arrives() -> None:
    """The wait ends at `until`, fixed when the result was seen: an outcome delivered half an
    hour late waits half an hour less, not the full length again (review of #59)."""
    fakes = Fakes(script={"building": [SILENT]})
    late = timedelta(minutes=30)

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "building")
            seen = (await k.clock.now()).timestamp()
            reset = datetime.fromtimestamp(seen + 7200, UTC).isoformat()
            detail = {"head": "h", **capacity_wait(reset, seen)}
            await k.clock.advance(late)  # the observer saw it; the item hears of it later
            await send_outcome(
                k.engine, identifier, state="building", outcome="capacity", detail=detail
            )
            ends = timedelta(seconds=7200 + CAPACITY_MARGIN) - late
            one_timer(await k.idle_in(identifier, "waiting"), ends)
            await k.clock.advance(ends)
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    assert fakes.questions == []
    parked = next(event for event in fakes.events if event["state"] == "waiting")
    assert datetime.fromisoformat(parked["deadline"]) == datetime.fromisoformat(
        parked["detail"]["until"]
    )


def test_an_item_started_on_a_table_without_capacity_keeps_todays_path() -> None:
    """Items admitted before the release keep the table they started with (SY-DEC-017): a
    `capacity` outcome is one their building state does not have, so it is not acted on and the
    limit, the retry and the decision apply as before, with no defect."""
    old = verify_table_text().replace(', capacity = "waiting"', "")
    assert "capacity" not in "".join(line for line in old.splitlines() if line.startswith("next"))
    table = load(old)
    fakes = Fakes(script={"building": [SILENT, SILENT]})
    hour = timedelta(hours=1)

    async def scenario() -> Any:
        async with kernel(fakes, table) as k:
            identifier = await k.start(table=table)
            for attempt in (1, 2):
                await k.idle_in(identifier, "building")
                now = (await k.clock.now()).timestamp()
                detail = {"head": "h", **capacity_wait(None, now)}
                await send_outcome(
                    k.engine, identifier, state="building", outcome="capacity", detail=detail
                )
                read = await until(
                    lambda: k.engine.recorded(identifier),
                    lambda r, n=attempt: r.idle and len(r.signals) == n,  # type: ignore[misc]
                    "the capacity outcome read",
                )
                assert read.defect is None and fakes.states()[-1] == "building"
                await k.clock.advance(hour)
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    assert "waiting" not in fakes.states()
    limits = [(e["from_state"], e["state"]) for e in fakes.events if e["cause"] == "limit"]
    assert limits == [("building", "building"), ("building", "decision")]


def test_a_wait_on_another_need_still_takes_its_default_when_its_limit_passes() -> None:
    """Only a wait whose need names what its limit stands for closes at the limit: a gap's wait,
    and a wait whose need names an outcome the state does not have, go to a decision."""
    gap: Reply = {"outcome": "gap", "detail": {"need": "secret:deploy-key", "limit": "2h"}}
    odd: Reply = {"outcome": "gap", "detail": {"need": "x", "limit": "2h", "at_limit": "merged"}}
    # Not a string at all: never an outcome, and no defect when the limit passes.
    listed: Reply = {
        "outcome": "gap",
        "detail": {"need": "x", "limit": "2h", "at_limit": ["closed"]},
    }
    mapped: Reply = {"outcome": "gap", "detail": {"need": "x", "limit": "2h", "at_limit": {"a": 1}}}
    fakes = Fakes(script={"preflight": [gap, odd, listed, mapped]})
    # The decision at each passed limit is policy's (resume), so the table's once-only rule
    # (SY-V3-CHURN-BOUNDED) does not send the item to a person.
    fakes.decisions = [{"answer": "resume", "reverse": "Send another answer."}] * 4

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            for _ in range(4):
                one_timer(await k.idle_in(identifier, "waiting"), timedelta(hours=2))
                await k.clock.advance(timedelta(hours=2))
                await k.idle_in(identifier, "waiting")  # the decision resumed the wait
                await send_outcome(k.engine, identifier, state="waiting", outcome="closed")
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    assert [q["cause"] for q in fakes.questions] == ["limit"] * 4


def test_a_terminated_job_ends_the_stay_at_once_by_the_tables_default() -> None:
    """Owner, 2026-12-08: once the work has ended with nothing the state can use (ENDED), the
    stay does not wait out its limit. A lost report (route retry) takes the default at once as
    the limit would (building: dispatched again); a failure takes the table's failure
    destination at once, spending no retry. No clock moves: nothing waits for the hour."""
    withdraw = {"answer": "withdraw", "reverse": "admit it again"}

    async def run(first: dict[str, Any], second: dict[str, Any] | None) -> Fakes:
        fakes = Fakes(script={"building": [SILENT, SILENT]}, decisions=[withdraw])
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "building")
            await send_outcome(k.engine, identifier, state="building", outcome=ENDED, detail=first)
            if second is not None:
                await until(
                    lambda: asyncio.sleep(0, fakes.calls_for("building")),
                    lambda calls: len(calls) == 2,
                    "the build dispatched again at once",
                )
                await send_outcome(
                    k.engine, identifier, state="building", outcome=ENDED, detail=second
                )
            assert (await k.result(identifier))["state"] == "withdrawn"
        return fakes

    lost = {"reason": "push's report was cut", "route": "retry"}
    failed = {"reason": "the Job failed", "route": "failure"}
    fakes = asyncio.run(run(lost, failed))
    ended = [e for e in fakes.events if e.get("from_state") == "building" and e.get("ended")]
    assert [(e["cause"], e["state"], e["ended"]) for e in ended] == [
        ("limit", "building", "push's report was cut"),
        ("owner-failed", "decision", "the Job failed"),
    ]
    # A failure on the first dispatch goes to the decision at once: no second build.
    fakes = asyncio.run(run(failed, None))
    assert len(fakes.calls_for("building")) == 1


@dataclass
class Booked(Fakes):
    """Fakes whose recorder is also the kernel's own Ledger on a real, migrated Postgres: what
    the item's record keeps is read back from its item_run rows and ledger Events."""

    books: Any = None

    def record(self, event: Mapping[str, Any]) -> None:
        # Postgres first: a test that waits on `events` reads the runs only once they are
        # committed. The worker does not wait for a step still in its thread when cancelled,
        # so a state seen in `events` first may not be in Postgres yet when the runs are read.
        self.books.record(event)
        super().record(event)


@contextmanager
def booked(fakes: Booked) -> Iterator[Callable[[], list[dict[str, Any]]]]:
    """A fresh migrated database holding tenant acme and its ITEM-1, the fakes' recorder
    writing to it; yields how to read back ITEM-1's runs, each with its Event's facts."""
    import psycopg
    import psycopg.conninfo
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    from sortyard.kernel.ledger import Ledger
    from tests.api_harness import INSTALLATION
    from tests.pg import migrated_database

    for database in migrated_database():
        info = psycopg.conninfo.make_conninfo(dbname=database.name)
        opener = functools.partial(psycopg.connect, info)
        with opener(autocommit=True) as conn:
            conn.execute(
                "INSERT INTO sortyard.installation (doc) VALUES (%s)", [Jsonb(INSTALLATION)]
            )
            doc = {"id": "acme", "installation_id": INSTALLATION["id"], "name": "acme"}
            conn.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(doc)])
        fakes.books = Ledger(opener)
        fakes.books.create_item(tenant="acme", item="ITEM-1", project="p", title="t")

        def runs(opener: Callable[[], Any] = opener) -> list[dict[str, Any]]:
            with opener() as conn, conn.cursor(row_factory=dict_row) as cursor:
                rows: list[dict[str, Any]] = cursor.execute(
                    "SELECT r.state, r.from_state, r.cause, r.detail, e.doc -> 'facts' AS facts"
                    " FROM sortyard.item_run AS r JOIN sortyard.event AS e ON e.id = r.event_id"
                    " WHERE r.workspace_id = 'acme' AND r.item_id = 'ITEM-1' ORDER BY r.sequence"
                ).fetchall()
                return rows

        yield runs


def _reason_kept(run: Mapping[str, Any]) -> bool:
    return "ended" in (run["detail"] or {}) or "ended" in run["facts"]


@requires_postgres
def test_an_owners_ended_reply_keeps_its_reason_on_the_next_stay_the_event_and_the_decision() -> (
    None
):
    """sy-branch-reuse-after-merge finding 3, CASES 1-2: the checking owner replies @ended itself
    (no observer signal) with route failure and a reason. The item_run row of the stay entered
    next has the reason in its detail, the ledger Event of the transition carries it in its
    facts, and the decision it leads to is asked with it, so a person sees why. Only the stay
    entered from that reply keeps it: the stays after the decision record none."""
    why = "no pull request for branch sortyard/ITEM-1"
    ended: Reply = {"outcome": ENDED, "detail": {"route": "failure", "reason": why}}
    withdraw = {"answer": "withdraw", "reverse": "admit it again"}
    fakes = Booked(script={"checking": [ended]}, decisions=[withdraw])

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            return await k.result(await k.start())

    with booked(fakes) as runs:
        assert asyncio.run(scenario())["state"] == "withdrawn"
        kept = runs()
    (moved,) = [r for r in kept if r["from_state"] == "checking"]
    assert (moved["cause"], moved["state"]) == ("owner-failed", "decision")
    assert moved["detail"]["ended"] == why  # the item_run row of the stay entered next
    assert moved["facts"]["ended"] == why  # the ledger Event of the transition
    assert not any(_reason_kept(r) for r in kept if r is not moved)
    (question,) = fakes.questions
    assert question["state"] == "checking" and question["detail"]["ended"] == why


@requires_postgres
def test_two_ended_failures_with_other_reasons_are_the_same_question_asked_again() -> None:
    """A policy that answers resume to a checking failure, then again to the next one with
    another reason, is asked a repetition: the second goes to a person (as before the reason
    was kept), and the question the person answers says why."""
    first, second = "no pull request for branch sortyard/ITEM-1", "the provider said 502"
    replies: list[Reply] = [
        {"outcome": ENDED, "detail": {"route": "failure", "reason": why}} for why in (first, second)
    ]
    resume = {"answer": "resume", "reverse": "send the item another answer"}
    fakes = Booked(script={"checking": replies}, decisions=[resume, resume])

    async def scenario() -> None:
        async with kernel(fakes) as k:
            await k.idle_in(await k.start(), "escalated")

    with booked(fakes) as runs:
        asyncio.run(scenario())
        kept = runs()
    assert [q["detail"]["ended"] for q in fakes.questions] == [first, second]
    decided = [e["decision"] for e in fakes.events if e["cause"] == "decision"]
    assert [(d["answer"], d["source"]) for d in decided] == [
        ("resume", "policy"),
        ("escalate", "repeat"),
    ]
    (person,) = fakes.calls_for("escalated")
    assert person["detail"]["question"]["detail"]["ended"] == second
    failed = [r for r in kept if r["from_state"] == "checking"]
    assert [(r["detail"]["ended"], r["facts"]["ended"]) for r in failed] == [
        (first, first),
        (second, second),
    ]


@requires_postgres
def test_a_stay_that_ends_at_its_limit_records_no_ended_reason() -> None:
    """CASE 3: a stay that ends at its limit with no @ended reply records no `ended` reason, on
    the stays it leads to (their item_run rows), their Events or a decision's question."""
    wait = {"answer": "wait", "reverse": "send the item another answer"}
    fakes = Booked(script={"merging": [SILENT] * 8}, decisions=[wait])

    async def limit() -> None:
        async with kernel(fakes) as k:
            identifier = await k.start()
            for _ in range(4):
                await k.idle_in(identifier, "merging")
                await k.clock.advance(timedelta(minutes=30))
            await k.idle_in(identifier, "waiting")

    with booked(fakes) as runs:
        asyncio.run(limit())
        kept = runs()
    limited = [r for r in kept if r["from_state"] == "merging"]
    assert limited and all(r["cause"] == "limit" for r in limited)
    assert not any(_reason_kept(r) for r in kept)
    assert fakes.questions and all("ended" not in q["detail"] for q in fakes.questions)


@requires_postgres
def test_a_timed_need_that_ends_after_an_ended_failure_records_no_ended_reason() -> None:
    """CASE 3 through a need whose timer gives its outcome (a model-capacity wait): a recheck
    during the wait, checking replies @ended, the decision answers wait; when that wait ends
    silently at its time, the stays that follow record no `ended` reason of the earlier one."""
    why = "no pull request for branch sortyard/ITEM-1"
    ended: Reply = {"outcome": ENDED, "detail": {"route": "failure", "reason": why}}
    recheck = {"answer": "recheck", "reverse": "send the item another answer"}
    wait = {"answer": "wait", "reverse": "send the item another answer"}
    fakes = Booked(script={"building": [SILENT], "checking": [ended]}, decisions=[recheck, wait])

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "building")
            now = (await k.clock.now()).timestamp()
            reset = datetime.fromtimestamp(now + 7200, UTC).isoformat()
            detail = {"head": "h", **capacity_wait(reset, now)}
            await send_outcome(
                k.engine, identifier, state="building", outcome="capacity", detail=detail
            )
            await k.idle_in(identifier, "waiting")
            await send_request(
                k.engine, identifier, request_id="r1", answer="recheck", reason="", by=OPERATOR
            )
            await until(
                lambda: asyncio.sleep(0, fakes.states()),
                lambda states: states.count("waiting") == 2,
                "the wait answered after the failure",
            )
            await k.clock.advance(timedelta(seconds=7200 + CAPACITY_MARGIN))
            return await k.result(identifier)

    with booked(fakes) as runs:
        assert asyncio.run(scenario())["state"] == "merged"
        kept = runs()
    (moved,) = [r for r in kept if r["from_state"] == "checking" and r["cause"] == "owner-failed"]
    assert moved["detail"]["ended"] == why and moved["facts"]["ended"] == why
    waits = [r for r in kept if r["state"] == "waiting"]
    assert len(waits) == 2
    after = kept[kept.index(waits[-1]) :]
    assert [r["from_state"] for r in after[1:2]] == ["waiting"]
    assert after[1]["cause"] == "outcome"  # the timer's outcome, not the default
    assert not any(_reason_kept(r) for r in after)


def test_an_outcome_from_an_ended_job_the_state_does_not_take_ends_the_stay_as_a_failure() -> None:
    """#238 review: an outcome read from an ended Job (JOB_ENDED on its input) that the pinned
    table does not take for this state ends the stay as a failure, not at the limit; the same
    outcome as an ordinary signal is passed over as before."""
    withdraw = {"answer": "withdraw", "reverse": "admit it again"}
    fakes = Fakes(script={"building": [SILENT]}, decisions=[withdraw])

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "building")
            await send_outcome(k.engine, identifier, state="building", outcome="moved")
            await k.idle_in(identifier, "building")  # passed over: no Job said it ended
            await send_outcome(
                k.engine, identifier, state="building", outcome="moved", job_ended=True
            )
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "withdrawn"
    (ended,) = [e for e in fakes.events if e.get("ended")]
    assert ended["cause"] == "owner-failed" and "moved" in ended["ended"]
    assert len(fakes.calls_for("building")) == 1


def test_an_outcome_the_state_does_not_know_waits_out_the_limit_then_gets_the_default() -> None:
    # The merge adapter answers with an outcome the table does not have, every time.
    exploded: Reply = {"outcome": "exploded"}
    fakes = Fakes(script={"merging": [exploded, exploded]})
    half_hour = timedelta(minutes=30)

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            # Not acted on at once: the item stays, inside its limit, dispatched once.
            one_timer(await k.idle_in(identifier, "merging"), half_hour)
            assert len(fakes.calls_for("merging")) == 1
            await k.clock.advance(half_hour)
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("merging")),
                lambda calls: len(calls) == 2,
                "the merge adapter dispatched again",
            )
            one_timer(await k.idle_in(identifier, "merging"), half_hour)
            # A real outcome inside the limit is still taken.
            await send_outcome(k.engine, identifier, state="merging", outcome="merged")
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    unknown = [event for event in fakes.events if event["cause"] == "unknown-outcome"]
    assert [(e["from_state"], e["state"], e["outcome"], e["action"]) for e in unknown] == [
        ("merging", "merging", "exploded", "update-branch")
    ]
    assert len(fakes.calls_for("merging")) == 2  # once per limit, not in a loop


def test_a_merge_that_never_happens_re_arms_a_bounded_number_of_times_then_is_decided() -> None:
    """Merging whose outcome never comes (checks on the head that never report) updates the
    branch and re-arms at each limit, three times, and then goes to a decision: it does not
    re-arm for ever."""
    wait = {"answer": "wait", "reverse": "send the item another answer"}
    fakes = Fakes(script={"merging": [SILENT] * 8}, decisions=[wait])
    half_hour = timedelta(minutes=30)

    async def scenario() -> None:
        async with kernel(fakes) as k:
            identifier = await k.start()
            for dispatched in (1, 2, 3, 4):
                one_timer(await k.idle_in(identifier, "merging"), half_hour)
                assert len(fakes.calls_for("merging")) == dispatched
                await k.clock.advance(half_hour)
            await k.idle_in(identifier, "waiting")

    asyncio.run(scenario())
    merging = fakes.calls_for("merging")
    # The first call merges; each one after a passed limit is told to update the branch.
    assert [call["action"] for call in merging] == [None, *["update-branch"] * 3]
    assert len({call["dispatch"] for call in merging}) == 4
    assert fakes.states()[-6:] == [*["merging"] * 4, "decision", "waiting"]
    (question,) = fakes.questions
    assert (question["state"], question["cause"], question["action"]) == (
        "merging",
        "limit",
        "update-branch",
    )


def test_a_decision_that_repeats_goes_to_a_person_instead_of_going_round_again() -> None:
    """The same question straight after the same answer (here the policy's) is not answered
    that way again: the on-repeat answer escalates it to a person, who answers by request."""
    # The executor reports "no change" every time and the policy answers rebuild each time.
    no_change: Reply = {"outcome": "no-change"}
    rebuild = {"answer": "rebuild", "reverse": "Send the item another answer."}
    fakes = Fakes(script={"building": [no_change] * 2}, decisions=[rebuild, rebuild, rebuild])

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            # Two builds, two decisions, and the item waits on a person with a timer running.
            escalated = await k.idle_in(identifier, "escalated")
            one_timer(escalated, timedelta(hours=24))
            assert len(fakes.calls_for("building")) == 2
            assert len(fakes.questions) == 2
            # A person answers with a request: rebuild, and the build now succeeds.
            await send_request(
                k.engine, identifier, request_id="r1", answer="rebuild", reason="", by=OPERATOR
            )
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    decided = [event["decision"] for event in fakes.events if event["cause"] == "decision"]
    assert [(d["answer"], d["source"]) for d in decided] == [
        ("rebuild", "policy"),
        ("escalate", "repeat"),
        ("rebuild", "policy"),
    ]
    assert all(d["reverse"].strip() for d in decided)
    (person,) = fakes.calls_for("escalated")
    assert person["owner"] == "person"
    assert person["detail"]["need"] == "a-different-answer"
    question = person["detail"]["question"]
    assert question["state"] == "building" and question["outcome"] == "no-change"
    assert len(fakes.calls_for("building")) == 3


def test_replies_that_are_not_understood_never_stop_an_item() -> None:
    no_change: Reply = {"outcome": "no-change"}
    # Owner replies that carry no outcome the workflow can read count as "will report later".
    fakes = Fakes(
        script={
            "preflight": [{"outcome": 7}],
            "building": [no_change, {"detail": "not a mapping"}],
            "checking": [["green"]],  # type: ignore[list-item]
        }
    )
    # A decision answer that is not an answer falls through to the table's default.
    fakes.decisions = [{"answer": ["rebuild"], "reverse": "x"}]

    async def scenario() -> tuple[Any, Recorded]:
        async with kernel(fakes) as k:
            identifier = await k.start()
            for state, outcome in (("preflight", "ready"), ("building", "built")):
                await k.idle_in(identifier, state)
                await send_outcome(k.engine, identifier, state=state, outcome=outcome)
            await k.idle_in(identifier, "checking")
            await send_outcome(k.engine, identifier, state="checking", outcome="green")
            return await k.result(identifier), await k.engine.recorded(identifier)

    result, recorded = asyncio.run(scenario())
    assert result["state"] == "merged" and recorded.defect is None
    decided = [event["decision"] for event in fakes.events if event["cause"] == "decision"]
    assert [(d["answer"], d["source"]) for d in decided] == [("resume", "table")]


def test_a_worker_or_an_item_that_cannot_run_the_table_is_refused_at_the_start() -> None:
    fakes = Fakes()
    owners = {state.owner: fakes.owner for state in verify_table().states.values() if state.owner}
    del owners["reviewer"]
    with pytest.raises(ValueError, match=r"no owner registered for \['reviewer'\]"):
        register(
            Registry(),
            owners=owners,
            decide=fakes.decide,
            record=fakes.record,
            table=verify_table(),
        )

    async def scenario() -> None:
        async with kernel(fakes) as k:
            for bad in ({"answer": ["rebuild"], "reverse": "x"}, {"answer": "rebuild"}, {}):
                with pytest.raises(ValueError, match="decision_default must name an answer"):
                    await k.start(decision_default=bad)

    asyncio.run(scenario())


def test_an_item_cannot_start_on_a_risk_tier_the_table_has_no_limit_for() -> None:
    async def scenario() -> None:
        async with kernel(Fakes()) as k:
            with pytest.raises(ValueError, match="no limit for risk tier 'extreme'"):
                await k.start(risk_tier="extreme")
            low = await k.start("LOW", risk_tier="low")
            assert (await k.result(low))["state"] == "merged"

    asyncio.run(scenario())


class Ruled(Fakes):
    """The fakes, with the decision step on the shipped decision policy."""

    def decide(self, question: Mapping[str, Any]) -> Reply:
        self.questions.append(question)
        return policy.shipped().decide(question)


# How an item comes to rest in each state an item can stay in: the owners' script.
PARKED: dict[str, dict[str, list[Reply]]] = {
    "admitted": {"admitted": [SILENT]},
    "preflight": {"preflight": [SILENT]},
    "building": {"building": [SILENT]},
    "checking": {"checking": [SILENT]},
    "reviewing": {"reviewing": [SILENT]},
    "fixing": {"checking": [{"outcome": "red", "detail": {"finding": "lint"}}], "fixing": [SILENT]},
    "merging": {"merging": [SILENT]},
    "waiting": {"preflight": [{"outcome": "gap", "detail": {"need": "secret:X"}}]},
    "escalated": {"building": [{"outcome": "no-change"}] * 2},
}
# The shipped one-pass table's own stays (SY-DEC-043): findings go to fixing, a red check
# before the review to fixing-checks, and the checks after a fix are their own state.
_FOUND: Reply = {
    "outcome": "findings",
    "detail": {"head": "a" * 40, "finding": "k", "findings": [{"key": "k", "text": "t"}]},
}
_FIXED: Reply = {"outcome": "fixed", "detail": {"head": "b" * 40}}
PARKED_ONE_PASS: dict[str, dict[str, list[Reply]]] = {
    **{k: v for k, v in PARKED.items() if k != "preflight"},
    # The planning stage (G3) in place of preflight: its gap is the wait, which holds no slot;
    # the CI provider's outage is a wait of its own.
    "planning": {"planning": [SILENT]},
    "waiting": {"planning": [{"outcome": "gap", "detail": {"need": "secret:X"}}]},
    "waiting-on-ci": {
        "checking": [
            {"outcome": "dependency-unavailable", "detail": {"need": "dependency:github-actions"}}
        ]
    },
    "fixing": {"reviewing": [_FOUND], "fixing": [SILENT]},
    "fixing-checks": {
        "checking": [{"outcome": "red", "detail": {"finding": "lint"}}],
        "fixing-checks": [SILENT],
    },
    "checking-after-fix": {
        "reviewing": [_FOUND],
        "fixing": [_FIXED],
        "checking-after-fix": [SILENT],
    },
    "waiting-after-fix": {
        "reviewing": [_FOUND],
        "fixing": [_FIXED],
        "checking-after-fix": [
            {"outcome": "dependency-unavailable", "detail": {"need": "dependency:github-actions"}}
        ],
    },
    # Red on the base too (sy-red-on-base): the base-green waits, before and after the fix.
    "waiting-on-base": {"checking": [{"outcome": "red-on-base", "detail": {"need": "base-green"}}]},
    "waiting-on-base-after-fix": {
        "reviewing": [_FOUND],
        "fixing": [_FIXED],
        "checking-after-fix": [{"outcome": "red-on-base", "detail": {"need": "base-green"}}],
    },
}
OPERATOR = {"kind": "operator", "id": "op-1", "role": "operator"}


async def withdraw(k: Kernel, identifier: str, request_id: str, by: Mapping[str, Any]) -> None:
    await send_request(
        k.engine, identifier, request_id=request_id, answer="withdraw", reason="moving", by=by
    )


@pytest.mark.parametrize("shipped_table", [True, False], ids=["shipped", "verify"])
def test_an_operator_withdraw_request_takes_an_item_from_any_state_to_withdrawn(
    shipped_table: bool,
) -> None:
    """An operator withdraw request takes an item from any state to withdrawn and nothing
    drives it afterwards: on the shipped one-pass table and on the verify-round fixture."""
    table = shipped() if shipped_table else verify_table()
    parked = PARKED_ONE_PASS if shipped_table else PARKED
    stays = {s.name for s in table.states.values() if not (s.terminal or s.decision)}
    assert set(parked) == stays  # any state: a state added to the table must be added here
    fakes = Ruled()

    def mine(item: str, entries: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        return [entry for entry in entries if entry["item"] == item]

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            ended = {}
            for state, script in parked.items():
                item = f"FROM-{state}"
                fakes.script.update({f"{item}/{at}": list(does) for at, does in script.items()})
                identifier = await k.start(item, table=table)
                await k.idle_in(identifier, state)
                calls = len(mine(item, fakes.calls))
                await withdraw(k, identifier, "req-1", OPERATOR)
                await withdraw(k, identifier, "req-1", OPERATOR)  # delivered twice
                assert (await k.result(identifier))["state"] == "withdrawn"
                events = mine(item, fakes.events)
                asked, last = events[-2], events[-1]
                assert (asked["from_state"], asked["state"], asked["cause"]) == (
                    state,
                    "decision",
                    "request",
                )
                assert (last["state"], last["state_kind"], last["owner"]) == (
                    "withdrawn",
                    "terminal",
                    None,
                )
                # The record says who asked, what was answered and where the answer came from.
                decision = last["decision"]
                assert (decision["answer"], decision["source"]) == ("withdraw", "policy")
                assert decision["question"]["request"]["by"] == OPERATOR
                assert decision["reverse"].strip()
                # No owner was dispatched for the request, and the item never merged: no
                # transition of it carries the merged lifecycle kind.
                assert len(mine(item, fakes.calls)) == calls
                assert "merged" not in [event["state"] for event in events]
                assert "merged" not in [lifecycle_kind(event) for event in events]
                assert lifecycle_kind(last) is None
                ended[identifier] = (state, len(events), calls)
            # Afterwards: what the owners report late, a second withdrawal, another request
            # and every limit passing reach nothing. The workflows have ended.
            for identifier, (state, _, _) in ended.items():
                late = next(iter(table.state(state).next))
                with pytest.raises(WorkflowNotFound):
                    await send_outcome(k.engine, identifier, state=state, outcome=late)
                with pytest.raises(WorkflowNotFound):
                    await withdraw(k, identifier, "req-2", OPERATOR)
            await k.clock.advance(timedelta(days=30))
            for identifier, (state, recorded_then, called_then) in ended.items():
                item = f"FROM-{state}"
                recorded = await k.engine.recorded(identifier)
                assert (recorded.status, recorded.pending_timers) == ("completed", ())
                assert len(mine(item, fakes.events)) == recorded_then
                assert len(mine(item, fakes.calls)) == called_then

    asyncio.run(scenario())


def test_a_withdraw_request_from_any_other_role_is_not_honoured_and_a_merged_item_stays_merged() -> (  # noqa: E501
    None
):
    """A withdraw request from a role the policy does not grant it to changes nothing: the
    stay it interrupted carries on. Withdrawing a merged item changes nothing either. (An admin
    is granted every answer of a person since D3.)"""
    fakes = Ruled(script={"building": [SILENT]})
    others: list[dict[str, Any]] = [
        {"kind": "operator", "id": "op-2", "role": role}
        for role in ("viewer", "conductor", "grooming-agent", "build-worker", "sensor")
    ]
    # Who it is or says it is does not count: only the role the API wrote does.
    others += [{"kind": "operator", "id": "operator"}, {"kind": "operator", "role": ["operator"]}]

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "building")
            for number, by in enumerate(others):
                await withdraw(k, identifier, f"req-{number}", by)
            await until(
                lambda: asyncio.sleep(0, fakes.questions),
                lambda asked: len(asked) == len(others),
                "every request decided",
            )
            await k.idle_in(identifier, "building")
            # A request for another answer by an operator is not a withdrawal either.
            await send_request(
                k.engine, identifier, request_id="resume", answer="resume", reason="", by=OPERATOR
            )
            await until(
                lambda: asyncio.sleep(0, fakes.questions),
                lambda asked: len(asked) == len(others) + 1,
                "the resume request decided",
            )
            await k.idle_in(identifier, "building")
            await send_outcome(k.engine, identifier, state="building", outcome="built")
            result = await k.result(identifier)
            with pytest.raises(WorkflowNotFound):
                await withdraw(k, identifier, "late", OPERATOR)
            return result

    assert asyncio.run(scenario())["state"] == "merged"
    answers = [e["decision"] for e in fakes.events if e["cause"] == "decision"]
    assert [(d["answer"], d["source"]) for d in answers] == [("resume", "table")] * (
        len(others) + 1
    )
    # The one build was never dispatched again, and the item went on to merge.
    assert len(fakes.calls_for("building")) == 1
    assert "withdrawn" not in fakes.states() and fakes.states()[-1] == "merged"


def test_a_fix_that_changes_nothing_goes_back_to_checking_and_an_operator_recheck_is_honoured() -> (
    None
):
    """SY-V3-RED-FIXED-ON-BASE: a fix that finds nothing in the change to fix answers no-change
    and the item goes back to checking, where its checks (run again on its base) pass and it
    merges with no hand step. A red that is still red after a no-change fix comes back to
    fixing with the same finding, and is fixed: a no-change round is not a stop (SY-DEC-034),
    the next fix sees it in its history. An operator's request to recheck takes an item
    waiting on a need back to checking."""
    red = {"outcome": "red", "detail": {"finding": "checks failed: pr-tests"}}
    no_change = {"outcome": "no-change", "detail": {"head": "abc"}}
    fakes = Ruled(
        script={
            "GONE/checking": [red],
            "GONE/fixing": [no_change],
            "STILL/checking": [red, red],
            "STILL/fixing": [no_change],
            "STUCK/preflight": [{"outcome": "gap", "detail": {"need": "secret:X"}}],
        }
    )

    async def scenario() -> None:
        async with kernel(fakes) as k:
            # Fixed on the base: red, a fix that changes nothing, checked again, green, merged.
            gone = await k.start("GONE")
            assert (await k.result(gone))["state"] == "merged"
            moves = [(e["from_state"], e["state"]) for e in fakes.events if e["item"] == "GONE"]
            assert ("checking", "fixing") in moves and ("fixing", "checking") in moves
            assert len([c for c in fakes.calls_for("fixing") if c["item"] == "GONE"]) == 1
            assert not [q for q in fakes.questions if q["item"] == "GONE"]

            # Still red after a fix that changed nothing: the same finding enters fixing again,
            # with no decision, and the round that changed nothing is in the fix's history.
            still = await k.start("STILL")
            assert (await k.result(still))["state"] == "merged"  # the next fix fixes it
            assert not [q for q in fakes.questions if q["item"] == "STILL"]
            fixes = [c for c in fakes.calls_for("fixing") if c["item"] == "STILL"]
            assert [r["outcome"] for r in fixes[1]["history"]] == ["built", "no-change"]
            assert fixes[1]["history"][-1]["finding"] == "checks failed: pr-tests"

            # Waiting on a need: an operator's recheck request goes to checking, and on.
            stuck = await k.start("STUCK")
            await k.idle_in(stuck, "waiting")
            await send_request(
                k.engine, stuck, request_id="r1", answer="recheck", reason="", by=OPERATOR
            )
            assert (await k.result(stuck))["state"] == "merged"
            decision = next(
                e["decision"]
                for e in fakes.events
                if e["item"] == "STUCK" and e["cause"] == "decision"
            )
            assert (decision["answer"], decision["source"]) == ("recheck", "policy")
            assert ("decision", "checking") in [
                (e["from_state"], e["state"]) for e in fakes.events if e["item"] == "STUCK"
            ]

    asyncio.run(scenario())


# SY-V3-CHURN-BOUNDED: the table answers a question once; the round budget and the wait on a
# different answer are a person's to decide.


def finding(key: str) -> Reply:
    return {"outcome": "findings", "detail": {"finding": key}}


def decided(fakes: Fakes, item: str = "ITEM-1") -> list[tuple[str, str, str, str | None]]:
    """Each decision of the item: the state that asked, the cause, the answer and its source."""
    return [
        (q["state"], q["cause"], d["answer"], d["source"])
        for e in fakes.events
        if e["item"] == item and e["cause"] == "decision"
        for d, q in [(e["decision"], e["decision"]["question"])]
    ]


def test_a_second_table_resume_of_the_same_question_escalates_and_dispatches_nothing() -> None:
    """must_catch: an item answered resume by the table twice for the same decision question.
    As seen live (WALWARDEN-226, 230): a build that fails every dispatch went decision, resume,
    building, decision, wait, decision, resume, wait... for ever, holding its lane slot. Now the
    second time the table would answer resume, the decision escalates to a person: the item
    sits in escalated and no owner but the person's is called. An operator's answer sends it
    back to work through the queue (SY-V3-ESCALATION-FREES-SLOT)."""
    fakes = Ruled(script={"building": [SILENT] * 4})
    hour = timedelta(hours=1)

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            for _ in range(4):  # one retry, a decision (resume), one retry, a decision
                await k.idle_in(identifier, "building")
                await k.clock.advance(hour)
            escalated = await k.idle_in(identifier, "escalated")
            one_timer(escalated, timedelta(hours=24))
            # Hours pass short of the limit: nothing is built and nothing re-armed.
            await k.clock.advance(timedelta(hours=6))
            await k.idle_in(identifier, "escalated")
            # A request the policy does not grant changes nothing: still the person's.
            await send_request(
                k.engine, identifier, request_id="r1", answer="resume", reason="", by=OPERATOR
            )
            await until(
                lambda: asyncio.sleep(0, fakes.questions), lambda q: len(q) == 3, "r1 decided"
            )
            await k.idle_in(identifier, "escalated")
            # An operator's recheck is granted: the item goes on, and merges.
            await send_request(
                k.engine, identifier, request_id="r2", answer="recheck", reason="", by=OPERATOR
            )
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    assert decided(fakes) == [
        ("building", "limit", "resume", "table"),
        ("building", "limit", "escalate", "escalation"),
        ("escalated", "request", "resume", "table"),
        ("escalated", "request", "recheck", "policy"),
    ]
    assert len(fakes.calls_for("building")) == 4
    # Every model-free call while escalated was the person's owner; none was an executor's.
    persons = fakes.calls_for("escalated")
    assert [(c["owner"], c["cause"]) for c in persons] == [("person", "decision")]
    stays = [e for e in fakes.events if e["state"] == "escalated"]
    assert [(e["state_kind"], e["reason"]) for e in stays] == [("need", "person-must-answer")] * 2
    # The answer went to the queue first, then to the checks once dispatched again.
    assert fakes.states()[-6:-3] == ["decision", "admitted", "checking"]
    assert stays[0]["detail"]["question"]["state"] == "building"
    assert lifecycle_kind(stays[0]) == "readiness_hold"


def test_a_fix_that_churns_between_review_and_fixing_is_escalated_on_the_second_resume() -> None:
    """must_catch: as seen live (WW-PR-DEPLOY-GATE-INITDB-CAUSE), fixing hit its repeat-finding
    limit, the table answered resume, the rounds went on and fixing hit it again: the table
    answered resume again. Rounds in between do not make it a new question."""
    fakes = Fakes(script={"reviewing": [finding("F-1")] * 3})

    async def scenario() -> None:
        async with kernel(fakes, V3_TABLE) as k:
            await k.idle_in(await k.start(table=V3_TABLE), "escalated")

    asyncio.run(scenario())
    assert decided(fakes) == [
        ("fixing", "limit", "resume", "table"),
        ("fixing", "limit", "escalate", "escalation"),
    ]
    assert all(q["action"] == "narrow-or-split" for q in fakes.questions)
    assert len(fakes.calls_for("fixing")) == 2  # the executor was not sent a third time


def test_past_the_round_budget_the_item_goes_to_a_decision_a_person_answers() -> None:
    """must_catch: an item with more than the round budget of review rounds still fixing
    without a person deciding. Seven different findings: six fixes, and the seventh goes to a
    decision with the action narrow-or-split, which the table does not answer; policy may. A
    person's request starts the budget again."""
    budget = V3_TABLE.state("fixing").limit
    assert budget is not None and budget.rounds == 6
    reviews = [finding(f"F-{n}") for n in range(1, 8)]
    fakes = Fakes(
        script={"ITEM-1/reviewing": [*reviews, finding("F-8")], "ITEM-2/reviewing": list(reviews)}
    )
    recheck = {"answer": "recheck", "reverse": "Send the item another answer."}
    withdraw_it = {"answer": "withdraw", "reverse": "Admit the work again."}

    async def scenario() -> list[Any]:
        async with kernel(fakes, V3_TABLE) as k:
            first = await k.start(table=V3_TABLE)
            await k.idle_in(first, "escalated")
            assert len(fakes.calls_for("fixing")) == 6
            # A person decides: recheck. F-8 is fixed (round one again) and the item merges.
            fakes.decisions.append(recheck)
            await send_request(
                k.engine, first, request_id="r1", answer="recheck", reason="", by=OPERATOR
            )
            done = [await k.result(first)]
            # A policy that does answer the round budget's question is followed.
            fakes.decisions.append(withdraw_it)
            done.append(await k.result(await k.start("ITEM-2", table=V3_TABLE)))
            return done

    assert [r["state"] for r in asyncio.run(scenario())] == ["merged", "withdrawn"]
    assert decided(fakes) == [
        ("fixing", "rounds", "escalate", "escalation"),
        ("escalated", "request", "recheck", "policy"),
    ]
    assert decided(fakes, "ITEM-2") == [("fixing", "rounds", "withdraw", "policy")]
    asked = fakes.questions[0]
    assert (asked["cause"], asked["action"]) == ("rounds", "narrow-or-split")
    fixes = [c for c in fakes.calls_for("fixing") if c["item"] == "ITEM-1"]
    assert [c["detail"]["finding"] for c in fixes] == [*[f"F-{n}" for n in range(1, 7)], "F-8"]


def test_an_item_that_needs_a_few_fix_rounds_merges_as_before() -> None:
    """must_allow: an item that needs two or three fix rounds and then merges, as today."""
    fakes = Fakes(script={"reviewing": [finding("F-1"), finding("F-2"), finding("F-3")]})

    async def scenario() -> Any:
        async with kernel(fakes, V3_TABLE) as k:
            return await k.result(await k.start(table=V3_TABLE))

    assert asyncio.run(scenario())["state"] == "merged"
    assert len(fakes.calls_for("fixing")) == 3 and fakes.questions == []
    assert fakes.states().count("escalated") == 0


def test_a_decision_from_the_wait_on_a_different_answer_is_not_resumed_by_the_table() -> None:
    """The second live case's wait: an item that waits on "a different answer" (on a table
    whose on-repeat answer is still wait, as items started before the escalated state have)
    reaches its limit. The decision does not answer resume from the table: that went round
    every 24 hours for ever. It gives the on-repeat answer, with the escalation as its source."""
    table = load(verify_table_text().replace('on-repeat = "escalate"', 'on-repeat = "wait"'))
    no_change: Reply = {"outcome": "no-change"}
    rebuild = {"answer": "rebuild", "reverse": "Send the item another answer."}
    fakes = Fakes(script={"building": [no_change] * 2}, decisions=[rebuild, rebuild])

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            identifier = await k.start(table=table)
            one_timer(await k.idle_in(identifier, "waiting"), timedelta(hours=24))
            await k.clock.advance(timedelta(hours=24))
            await until(
                lambda: asyncio.sleep(0, fakes.questions), lambda q: len(q) == 3, "the decision"
            )
            await k.idle_in(identifier, "waiting")

    asyncio.run(scenario())
    assert decided(fakes) == [
        ("building", "outcome", "rebuild", "policy"),
        ("building", "outcome", "wait", "repeat"),
        ("waiting", "limit", "wait", "escalation"),
    ]


def test_a_policy_that_answers_escalate_records_what_the_person_must_answer() -> None:
    """Whatever gives the answer, an item that enters escalated carries the need and the
    question: here a policy answers the round budget's decision with escalate itself."""
    fakes = Fakes(script={"reviewing": [finding(f"F-{n}") for n in range(1, 8)]})
    fakes.decisions = [{"answer": "escalate", "reverse": "Send the item another answer."}]

    async def scenario() -> None:
        async with kernel(fakes, V3_TABLE) as k:
            await k.idle_in(await k.start(table=V3_TABLE), "escalated")

    asyncio.run(scenario())
    assert decided(fakes) == [("fixing", "rounds", "escalate", "policy")]
    (person,) = fakes.calls_for("escalated")
    assert person["detail"]["need"] == "a-different-answer"
    assert (person["detail"]["question"]["cause"], person["detail"]["question"]["action"]) == (
        "rounds",
        "narrow-or-split",
    )


def test_a_request_the_table_answers_does_not_restart_the_round_budget() -> None:
    """Only a person's request that is granted restarts the round budget. The red-main
    observer's evidence (a request for resume, which no policy rule grants and the table
    answers) arrives mid-fix and changes nothing: the seventh finding still goes to a person."""
    fakes = Ruled(
        script={
            "reviewing": [finding(f"F-{n}") for n in range(1, 8)],
            "fixing": [HAPPY["fixing"], HAPPY["fixing"], SILENT],
        }
    )
    reason = (
        "red-main evidence: run 7: the workflow ci (.github/workflows/ci.yml) failed again "
        "(failure) on main at abc, push run 7: https://example.test/7. Recorded as evidence "
        "on this item; no other item is admitted for it."
    )

    async def scenario() -> None:
        async with kernel(fakes, V3_TABLE) as k:
            identifier = await k.start(table=V3_TABLE)
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("fixing")),
                lambda calls: len(calls) == 3,
                "the third fix",
            )
            await k.idle_in(identifier, "fixing")
            await send_request(
                k.engine, identifier, request_id="ev-7", answer="resume", reason=reason, by=OPERATOR
            )
            await until(
                lambda: asyncio.sleep(0, fakes.questions), lambda q: len(q) == 1, "the evidence"
            )
            await k.idle_in(identifier, "fixing")
            await send_outcome(k.engine, identifier, state="fixing", outcome="fixed")
            await k.idle_in(identifier, "escalated")

    asyncio.run(scenario())
    assert decided(fakes) == [
        ("fixing", "request", "resume", "table"),
        ("fixing", "rounds", "escalate", "escalation"),
    ]
    assert len(fakes.calls_for("fixing")) == 6


# The version 1 table, with its wait on a need cut to a few seconds: these histories are made
# on the engine's development server, whose clock is the wall clock.
V1_TABLE = old_table(
    (pathlib.Path(__file__).parent / "item_states_v1.toml")
    .read_text()
    .replace('otherwise = "24h"', 'otherwise = "3s"')
)


@asynccontextmanager
async def serving(engine: Engine, fakes: Fakes, code: Any) -> AsyncIterator[None]:
    """A worker running the item workflow of `code` (a module with `register`)."""
    states = [*verify_table().states.values(), *shipped().states.values()]
    owners = {s.owner: fakes.owner for s in states if s.owner is not None}
    registry = Registry()
    code.register(registry, owners=owners, decide=fakes.decide, record=fakes.record)
    worker = asyncio.create_task(engine.run_worker(registry))
    try:
        yield
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def replayed_to_the_end(engine: Engine, identifier: str) -> Recorded:
    """Wait until the workflow ends, or its replay under the current code fails."""
    return await until(
        lambda: engine.recorded(identifier),
        lambda r: r.status != "running" or r.defect is not None,
        "the workflow to end or fail its replay",
    )


def test_a_workflow_started_on_the_old_code_replays_its_history_under_the_new_code() -> None:
    """An item in flight when this ships ran the code before it (`tests/item_v1.py`) on the
    version 1 table. Its history replays under the current code on exactly the path it took,
    or the engine refuses the replay and the item is stuck. Two histories: the first live
    case's shape (the table answered resume to the same fixing question twice, with rounds in
    between), and the second's (a repeated decision, the wait on a different answer, its limit
    and the table's resume back to the wait)."""
    fakes = Fakes(
        script={
            "WAITED/building": [{"outcome": "no-change"}] * 2,
            "CHURNED/reviewing": [finding("F-1")] * 3,
            "CHURNED/merging": [SILENT],
        }
    )

    async def scenario() -> list[Recorded]:
        async with local_engine() as local:
            engine = local.engine
            old = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, item_v1):
                waited = await start_item(engine, "WAITED", tenant="acme", table=V1_TABLE)
                await old.idle_in(waited, "waiting")
                await until(
                    lambda: asyncio.sleep(0, fakes.questions), lambda q: len(q) == 3, "decision"
                )
                await old.idle_in(waited, "waiting")
                churned = await start_item(engine, "CHURNED", tenant="acme", table=V1_TABLE)
                await old.idle_in(churned, "merging")
            # The old worker is gone; the current code takes both items from here.
            fakes.decisions.append({"answer": "withdraw", "reverse": "Admit it again."})
            async with serving(engine, fakes, current_item):
                await send_outcome(engine, churned, state="merging", outcome="merged")
                await send_request(
                    engine, waited, request_id="r1", answer="withdraw", reason="", by=OPERATOR
                )
                return [await replayed_to_the_end(engine, w) for w in (churned, waited)]

    ends = asyncio.run(scenario())
    assert [(r.status, r.defect) for r in ends] == [("completed", None), ("completed", None)]
    # The old code's decisions, as recorded: two table resumes of the same question, and a
    # repeat, a wait, and the table's resume back into the wait.
    assert decided(fakes, "CHURNED") == [("fixing", "limit", "resume", "table")] * 2
    assert decided(fakes, "WAITED")[:3] == [
        ("building", "outcome", "resume", "table"),
        ("building", "outcome", "wait", "repeat"),
        ("waiting", "limit", "resume", "table"),
    ]
    ended = {e["item"]: e["state"] for e in fakes.events}
    assert ended == {"CHURNED": "merged", "WAITED": "withdrawn"}


# SY-V3-REVIEW-BOUNDED: a review that keeps failing goes to a decision.


def test_reviewing_retries_twice_then_goes_to_a_decision() -> None:
    """must_catch: an item redispatched in reviewing more than the retry count without a
    decision. A reviewer that never gives a verdict (here: silent, then an answer that is not
    an outcome of reviewing, then a failed step) is dispatched three times in all, then the
    decision is asked with the action review-failed."""
    fakes = Fakes(script={"reviewing": [SILENT, {"outcome": "lgtm"}, SILENT, SILENT]})
    wait = {"answer": "wait", "reverse": "Send the item another answer."}
    fakes.decisions = [wait]
    half_hour = timedelta(minutes=30)

    async def scenario() -> None:
        async with kernel(fakes) as k:
            identifier = await k.start()
            for dispatched in (1, 2, 3):
                one_timer(await k.idle_in(identifier, "reviewing"), half_hour)
                assert len(fakes.calls_for("reviewing")) == dispatched
                await k.clock.advance(half_hour)
            await k.idle_in(identifier, "waiting")
            # However long it waits now, the reviewer is not dispatched again by itself.
            await k.clock.advance(timedelta(hours=6))
            await k.idle_in(identifier, "waiting")

    asyncio.run(scenario())
    reviews = fakes.calls_for("reviewing")
    assert [(c["attempt"], c["action"]) for c in reviews] == [
        (1, None),
        (2, "review-failed"),
        (3, "review-failed"),
    ]
    (question,) = [q for q in fakes.questions if q["state"] == "reviewing"]
    assert (question["cause"], question["action"]) == ("limit", "review-failed")


def test_a_review_that_fails_once_and_passes_on_the_redispatch_moves_on() -> None:
    """must_allow: a review that fails once and passes on the redispatch moves on as today."""
    fakes = Fakes(script={"reviewing": [SILENT]})

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "reviewing")
            await k.clock.advance(timedelta(minutes=30))
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    assert len(fakes.calls_for("reviewing")) == 2 and fakes.questions == []
    assert fakes.states()[-4:] == ["reviewing", "reviewing", "merging", "merged"]


def test_a_reviewer_that_never_answers_is_escalated_after_two_bounded_rounds() -> None:
    """The shipped sequence for a reviewer that never answers: three dispatches, the decision
    (the table's resume, given once), three more, and the same question again goes to a person.
    Six dispatches over three hours, then none; unanswered by its limit, it is withdrawn."""
    fakes = Ruled(script={"reviewing": [SILENT] * 7})
    half_hour = timedelta(minutes=30)

    async def scenario() -> None:
        async with kernel(fakes) as k:
            identifier = await k.start()
            for dispatched in range(1, 7):
                one_timer(await k.idle_in(identifier, "reviewing"), half_hour)
                assert len(fakes.calls_for("reviewing")) == dispatched
                await k.clock.advance(half_hour)
            await k.idle_in(identifier, "escalated")
            await k.clock.advance(timedelta(hours=24))  # unanswered: withdrawn, not re-armed
            assert (await k.result(identifier))["state"] == "withdrawn"

    asyncio.run(scenario())
    assert len(fakes.calls_for("reviewing")) == 6
    assert decided(fakes) == [
        ("reviewing", "limit", "resume", "table"),
        ("reviewing", "limit", "escalate", "escalation"),
        ("escalated", "limit", "withdraw", "policy"),
    ]
    assert len(fakes.calls_for("escalated")) == 1
    assert [c["action"] for c in fakes.calls_for("reviewing")] == [
        *[None, "review-failed", "review-failed"],
        *[None, "review-failed", "review-failed"],
    ]


# The shipped (version 2) table as it was before the capacity outcome (SORTYARD-258).
V2_TABLE = old_table((pathlib.Path(__file__).parent / "item_states_v2.toml").read_text())


@pytest.mark.parametrize(
    ("code", "table"), [(item_v1, V1_TABLE), (item_v2, V2_TABLE)], ids=["v1", "v2"]
)
def test_a_workflow_started_before_the_capacity_outcome_replays_and_keeps_todays_path(
    code: Any, table: StateTable
) -> None:
    """SY-V3-MODEL-CAPACITY-WAIT: an item in flight when the capacity outcome ships ran the code
    before it (`tests/item_v1.py` on the version 1 table, `tests/item_v2.py` on the version 2
    table, neither with `capacity`). Its history, which holds a wait on a need with its timer,
    replays under the current code; a `capacity` outcome sent to it afterwards is one its table
    does not have, so it is passed over, and the item goes on as before."""
    assert "capacity" not in "".join(str(dict(state.next)) for state in table.states.values())
    gap: Reply = {"outcome": "gap", "detail": {"need": "secret:deploy-key", "limit": "600s"}}
    fakes = Fakes(script={"OLD/preflight": [gap], "OLD/building": [SILENT]})

    async def scenario() -> Recorded:
        async with local_engine() as local:
            engine = local.engine
            old = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, code):
                identifier = await start_item(engine, "OLD", tenant="acme", table=table)
                await old.idle_in(identifier, "waiting")
            # The old worker is gone; the current code takes the item from here.
            async with serving(engine, fakes, current_item):
                await send_outcome(engine, identifier, state="waiting", outcome="closed")
                await old.idle_in(identifier, "building")
                now = datetime.now(UTC).timestamp()
                detail = {"head": "h", **capacity_wait(None, now)}
                await send_outcome(
                    engine, identifier, state="building", outcome="capacity", detail=detail
                )
                read = await until(
                    lambda: engine.recorded(identifier),
                    lambda r: r.defect is not None or (r.idle and len(r.signals) == 2),
                    "the capacity outcome read",
                )
                assert read.defect is None and fakes.states()[-1] == "building"
                await send_outcome(engine, identifier, state="building", outcome="built")
                return await replayed_to_the_end(engine, identifier)

    end = asyncio.run(scenario())
    assert (end.status, end.defect) == ("completed", None)
    assert fakes.states() == [
        *["admitted", "preflight", "waiting", "preflight", "building"],
        *["checking", "reviewing", "merging", "merged"],
    ]
    assert fakes.questions == []


# SY-V3-ESCALATION-FREES-SLOT: an escalated item gives its slot back, an answer takes it through
# the scheduler again, and its limit takes the declared default.


def no_change_twice() -> dict[str, list[Reply]]:
    """A fresh script (the fakes consume their lists): building finds no change twice."""
    return {"building": [{"outcome": "no-change"}] * 2}


def test_an_escalated_item_nobody_answers_is_withdrawn_at_its_limit_not_re_armed() -> None:
    """must_catch: an escalated item past its limit re-armed instead of taking the default. The
    decision is asked with the action unanswered and the shipped policy withdraws the item,
    recorded with the escalation's question for its filer."""
    fakes = Ruled(script=no_change_twice())

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            one_timer(await k.idle_in(identifier, "escalated"), timedelta(hours=24))
            await k.clock.advance(timedelta(hours=24))
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "withdrawn"
    assert decided(fakes)[-1] == ("escalated", "limit", "withdraw", "policy")
    withdrawn = fakes.events[-1]["decision"]
    assert withdrawn["question"]["action"] == "unanswered"
    assert withdrawn["question"]["detail"]["need"] == "a-different-answer"
    assert withdrawn["question"]["detail"]["question"]["state"] == "building"
    assert "replaces" in withdrawn["reverse"]
    assert len(fakes.calls_for("escalated")) == 1  # never dispatched again


async def states_of(fakes: Fakes, item: str) -> list[str]:
    return [event["state"] for event in fakes.events if event["item"] == item]


def test_a_persons_answer_sends_an_escalated_item_through_the_scheduler_again() -> None:
    """must_allow: a person answering before the limit (rebuild, recheck, withdraw) as today;
    the item gets a slot through the scheduler. An answer that sends it back to work goes to
    admitted first, and the work starts only when the scheduler dispatches it; withdraw ends
    it at once."""
    fakes = Fakes(script={f"{i}/building": [{"outcome": "no-change"}] * 2 for i in "ABC"})
    answers = {"A": "rebuild", "B": "recheck", "C": "withdraw"}
    fakes.script["A/admitted"] = [HAPPY["admitted"], SILENT]  # the scheduler holds A a while

    async def scenario() -> dict[str, Any]:
        ended = {}
        async with kernel(fakes) as k:
            for item, answer in answers.items():
                identifier = await k.start(item)
                stays = functools.partial(states_of, fakes, item)
                await until(stays, lambda states: states[-1:] == ["escalated"], f"{item} escalated")
                fakes.decisions[:] = [{"answer": answer, "reverse": "Answer again."}]
                await send_request(
                    k.engine, identifier, request_id="r", answer=answer, reason="", by=OPERATOR
                )
                if item == "A":
                    await k.idle_in(identifier, "admitted")  # no slot yet: no build either
                    assert [c["item"] for c in fakes.calls_for("building")].count("A") == 2
                    await send_outcome(k.engine, identifier, state="admitted", outcome="dispatched")
                ended[item] = (await k.result(identifier))["state"]
        return ended

    assert asyncio.run(scenario()) == {"A": "merged", "B": "merged", "C": "withdrawn"}
    path = {i: [e["state"] for e in fakes.events if e["item"] == i] for i in answers}
    after = {i: p[p.index("escalated") + 1 :][:3] for i, p in path.items()}
    assert after == {
        "A": ["decision", "admitted", "building"],
        "B": ["decision", "admitted", "checking"],
        "C": ["decision", "withdrawn"],
    }
    # A and B each asked the scheduler again; C did not.
    assert {i: [c["item"] for c in fakes.calls_for("admitted")].count(i) for i in answers} == {
        "A": 2,
        "B": 2,
        "C": 1,
    }


def short_waits(name: str) -> StateTable:
    """A frozen state table with its wait on a need cut to a few seconds."""
    text = (pathlib.Path(__file__).parent / name).read_text()
    return old_table(text.replace('otherwise = "24h"', 'otherwise = "3s"'))


@pytest.mark.parametrize(
    ("code", "table"),
    [(item_v2, "item_states_v2.toml"), (item_v2_capacity, "item_states_v2_capacity.toml")],
    ids=["v2-e7eb7b2", "v2-e1b9f50"],
)
def test_a_workflow_on_the_version_2_table_replays_its_history_under_the_new_code(
    code: Any, table: str
) -> None:
    """An item that escalated on version 2 code and table re-armed its escalated stay at each
    limit, holding its slot: as the code before the capacity outcome ran it (`tests/item_v2.py`,
    with the table of e7eb7b2), and as the release live since 2026-11-28 18:51Z runs it
    (`tests/item_v2_capacity.py`, e1b9f50). Its history, re-armed twice, replays under the
    current code on the path it took, and a person's answer then takes it on as version 2 did:
    straight to the work, not through the queue."""
    fakes = Fakes(script={"OLD/building": [{"outcome": "no-change"}] * 2})
    # The engine's development server runs on the wall clock: the wait is cut to a second.
    frozen = old_table(
        (pathlib.Path(__file__).parent / table)
        .read_text()
        .replace('otherwise = "24h"', 'otherwise = "1s"')
    )

    async def scenario() -> Recorded:
        async with local_engine() as local:
            engine = local.engine
            old = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, code):
                identifier = await start_item(engine, "OLD", tenant="acme", table=frozen)
                await old.idle_in(identifier, "escalated")
                await until(
                    lambda: asyncio.sleep(0, fakes.calls_for("escalated")),
                    lambda calls: len(calls) >= 3,
                    "the escalation re-armed twice",
                )
            fakes.decisions[:] = [{"answer": "recheck", "reverse": "Answer again."}]
            async with serving(engine, fakes, current_item):
                await send_request(
                    engine, identifier, request_id="r1", answer="recheck", reason="", by=OPERATOR
                )
                return await replayed_to_the_end(engine, identifier)

    ended = asyncio.run(scenario())
    assert (ended.status, ended.defect) == ("completed", None)
    path = fakes.states()
    assert path[path.index("escalated") :].count("escalated") >= 3
    assert path[-5:] == ["decision", "checking", "reviewing", "merging", "merged"]
    assert "admitted" not in path[1:]


def test_a_second_request_while_an_answered_item_waits_in_the_queue_does_not_skip_the_grant() -> (
    None
):
    """An answered item waits in admitted for the scheduler's grant. A second request answered
    while it waits (recheck again) does not send it to work without a slot: it stays queued,
    and its checks start only when the scheduler dispatches it."""
    fakes = Fakes(script={"building": [{"outcome": "no-change"}] * 2})
    fakes.script["admitted"] = [HAPPY["admitted"], SILENT, SILENT]
    recheck = {"answer": "recheck", "reverse": "Answer again."}

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "escalated")
            for number in (1, 2):
                fakes.decisions[:] = [recheck]
                await send_request(
                    k.engine,
                    identifier,
                    request_id=f"r{number}",
                    answer="recheck",
                    reason="",
                    by=OPERATOR,
                )
                await until(
                    lambda: asyncio.sleep(0, len(fakes.questions)),
                    functools.partial(operator.le, number + 2),  # two decisions before the requests
                    f"request {number} decided",
                )
                await k.idle_in(identifier, "admitted")
                assert "checking" not in fakes.states()
            await send_outcome(k.engine, identifier, state="admitted", outcome="dispatched")
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    path = fakes.states()
    after = path[path.index("escalated") + 1 :]
    assert after[:5] == ["decision", "admitted", "decision", "admitted", "checking"]
    assert len(fakes.calls_for("admitted")) == 3  # the scheduler was asked each time


def test_a_wait_answer_from_escalated_carries_the_need_and_the_question_into_the_wait() -> None:
    """A person answers wait: the item goes to admitted, then, once the scheduler dispatches it,
    to waiting, still on the need a different answer and with the question it was escalated
    with; the scheduler's dispatched outcome does not replace them."""
    fakes = Fakes(script=no_change_twice())
    wait = {"answer": "wait", "reverse": "Answer again."}

    async def scenario() -> None:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "escalated")
            fakes.decisions[:] = [wait]
            await send_request(
                k.engine, identifier, request_id="r1", answer="wait", reason="", by=OPERATOR
            )
            await k.idle_in(identifier, "waiting")

    asyncio.run(scenario())
    path = fakes.states()
    assert path[path.index("escalated") + 1 :] == ["decision", "admitted", "waiting"]
    (waited,) = fakes.calls_for("waiting")
    assert waited["detail"]["need"] == "a-different-answer"
    assert waited["detail"]["question"]["state"] == "building"


def review(*findings: dict[str, Any]) -> dict[str, Any]:
    """A full review's findings."""
    detail = {"head": "a" * 40, "finding": findings[0]["key"], "findings": list(findings)}
    return {"outcome": "findings", "detail": detail}


def verify(fixed: str, *new: dict[str, Any], outcome: str = "findings") -> dict[str, Any]:
    """A verify round's report, as the worker gives it: a "1" in `fixed` for each recorded
    finding fixed, in order, and the new findings. Its outcome is the worker's; the workflow
    judges the report itself."""
    return {"outcome": outcome, "detail": {"head": "a" * 40, "fixed": fixed, "new": list(new)}}


def first(key: str, kind: str | None = None) -> dict[str, str]:
    return {"key": key, "text": f"{key} is wrong", **({"kind": kind} if kind else {})}


def reviewed(script: list[Reply]) -> tuple[Fakes, Any]:
    fakes = Fakes(script={"reviewing": script})

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            return await k.result(await k.start())

    return fakes, asyncio.run(scenario())


def test_a_verify_round_lists_the_recorded_findings_and_approves_when_each_is_fixed() -> None:
    """The first review is the item's one full review and its findings are recorded; the next
    reviewing stay is a verify round given exactly those, and it approves when every one is
    reported fixed (SY-DEC-024)."""
    fakes, result = reviewed([review(first("k1"), first("k2")), verify("11", outcome="approved")])
    assert result["state"] == "merged"
    calls = fakes.calls_for("reviewing")
    assert calls[0]["detail"]["recorded"] is None  # the full review
    assert calls[1]["detail"]["recorded"] == [first("k1"), first("k2")]
    assert fakes.states().count("fixing") == 1
    # The stay's own run holds what it was given: the recorded set is on the reviewing run.
    stays = [event for event in fakes.events if event["state"] == "reviewing"]
    assert [stay["detail"]["recorded"] for stay in stays] == [None, [first("k1"), first("k2")]]


def test_a_verify_round_approves_only_when_every_recorded_finding_is_reported_fixed() -> None:
    """The worker's own outcome does not decide: an approval with a recorded finding not fixed,
    or with one not answered at all (`fixed` too short), goes to fixing with that finding."""
    for unfixed in (verify("10", outcome="approved"), verify("1", outcome="approved")):
        fakes, result = reviewed([review(first("k1"), first("k2")), unfixed, verify("11")])
        assert result["state"] == "merged" and fakes.states().count("fixing") == 2
        fix = fakes.calls_for("fixing")[1]["detail"]
        assert (fix["finding"], fix["findings"]) == ("k2", [first("k2")])


def test_a_new_ordinary_finding_of_a_verify_round_is_kept_as_noticed_and_does_not_block() -> None:
    fakes, result = reviewed(
        [review(first("k1")), verify("1", first("edge"), first("style", "other"))]
    )
    assert result["state"] == "merged" and fakes.states().count("fixing") == 1
    # Kept on the reviewing run as it closes (`left_detail`), not on the merging run.
    merging = next(event for event in fakes.events if event["state"] == "merging")
    assert merging["left_detail"]["noticed"] == [first("edge"), first("style", "other")]
    assert merging["left_detail"]["fixed"] == "1" and "noticed" not in merging["detail"]


def test_a_security_finding_of_a_verify_round_blocks_and_joins_the_recorded_set() -> None:
    """A new security or data-loss finding goes to fixing ahead of the recorded ones not fixed
    (so the repeat-finding limit sees the new key), and the next verify round is given it."""
    leak, loss = first("leak", "security"), first("loss", "data-loss")
    fakes, result = reviewed(
        [
            review(first("k1"), first("k2")),
            verify("01", first("edge"), leak),
            verify("111", loss),
            verify("1111"),
        ]
    )
    assert result["state"] == "merged" and fakes.states().count("fixing") == 3
    fixes = [call["detail"] for call in fakes.calls_for("fixing")[1:]]
    assert [[f["key"] for f in fix["findings"]] for fix in fixes] == [["leak", "k1"], ["loss"]]
    assert fixes[0]["finding"] == "leak" and "noticed" not in fixes[0]
    into_fixing = [event for event in fakes.events if event["state"] == "fixing"][1]
    assert into_fixing["left_detail"]["noticed"] == [first("edge")]
    recorded = [call["detail"]["recorded"] for call in fakes.calls_for("reviewing")[1:]]
    assert [[f["key"] for f in r] for r in recorded] == [
        ["k1", "k2"],
        ["k1", "k2", "leak"],
        ["k1", "k2", "leak", "loss"],
    ]


def test_a_recorded_finding_a_verify_round_never_sees_fixed_is_escalated_as_churn() -> None:
    """On versions 4 to 6 the repeat-finding limit still bounds the rounds: a recorded finding
    that each verify round reports not fixed comes back to fixing, and is escalated on the
    second resume as before."""
    fakes = Fakes(script={"reviewing": [review(first("k1")), *[verify("0")] * 3]})

    async def scenario() -> None:
        async with kernel(fakes, V6_TABLE) as k:
            await k.idle_in(await k.start(table=V6_TABLE), "escalated")

    asyncio.run(scenario())
    assert decided(fakes) == [
        ("fixing", "limit", "resume", "table"),
        ("fixing", "limit", "escalate", "escalation"),
    ]
    assert [c["detail"]["finding"] for c in fakes.calls_for("fixing")] == ["k1", "k1"]


def test_a_review_that_gave_no_verdict_leaves_the_next_stay_a_full_review() -> None:
    """The full review is spent only by a verdict: a capacity wait, then a review that never
    answers (its limit passes), leave the next reviewing stay a full review (SY-DEC-024)."""
    wait = timedelta(seconds=7200 + CAPACITY_MARGIN)
    fakes = Fakes(script={"reviewing": [None, SILENT, review(first("k1")), verify("1")]})

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            now = (await k.clock.now()).timestamp()
            reset = datetime.fromtimestamp(now + 7200, UTC).isoformat()
            capacity = {"outcome": "capacity", "detail": {"head": "h", **capacity_wait(reset, now)}}
            fakes.script["reviewing"][0] = capacity
            identifier = await k.start()
            await k.idle_in(identifier, "waiting")
            await k.clock.advance(wait)
            await until(
                lambda: asyncio.sleep(0, fakes.calls_for("reviewing")),
                lambda calls: len(calls) == 2,
                "the review after the wait",
            )
            await k.clock.advance(timedelta(hours=1))
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    calls = fakes.calls_for("reviewing")
    assert [call["detail"]["recorded"] for call in calls] == [None, None, None, [first("k1")]]


def test_a_review_whose_findings_did_not_all_fit_is_not_a_complete_record() -> None:
    """A full review that dropped findings, or a verify round whose security or data-loss
    findings did not all fit (`dropped`), blocks; the record is not whole, so the next
    reviewing stay is a full review again, and the marker of the overflow is never cleared by a
    verify answer (SY-DEC-024)."""
    more = first("more-blocking-findings", "security")
    full = review(first("k0"))
    full["detail"]["dropped"] = 3
    overflow = verify("1", first("leak", "security"), more)
    overflow["detail"]["dropped"] = 2
    fakes, result = reviewed(
        [full, review(first("k1")), overflow, review(first("k2")), verify("1")]
    )
    assert result["state"] == "merged" and fakes.states().count("fixing") == 4
    recorded = [call["detail"]["recorded"] for call in fakes.calls_for("reviewing")]
    assert recorded == [None, None, [first("k1")], None, [first("k2")]]


def test_a_review_of_a_commit_the_branch_has_moved_past_goes_back_to_checking() -> None:
    """`moved`: the branch moved past the commit checking found green while it was reviewed.
    No verdict is acted on: the item goes back to checking for the new head, and the full
    review is not spent (SY-DEC-024)."""
    moved = {"outcome": "moved", "detail": {"head": "a" * 40}}
    fakes, result = reviewed([moved, review(first("k1")), moved, verify("1")])
    assert result["state"] == "merged" and fakes.states().count("fixing") == 1
    assert fakes.states()[4:7] == ["reviewing", "checking", "reviewing"]
    recorded = [call["detail"]["recorded"] for call in fakes.calls_for("reviewing")]
    assert recorded == [None, None, [first("k1")], [first("k1")]]


def test_a_workflow_on_the_version_3_table_replays_without_change() -> None:
    """An item that started on version 3 and waits in its review, on the code before
    SY-DEC-024, goes on under the current code with the old rules: its second review is a full
    one (no recorded findings in the call), and its findings block."""
    fakes = Fakes(script={"reviewing": [SILENT, SILENT]})
    table = V3_TABLE
    assert table.version == 3

    async def scenario() -> Recorded:
        async with local_engine() as local:
            engine = local.engine
            async with serving(engine, fakes, item_v3):
                identifier = await start_item(engine, "OLD", tenant="acme", table=table)
                await until(
                    lambda: asyncio.sleep(0, fakes.calls_for("reviewing")),
                    lambda calls: len(calls) == 1,
                    "the first review dispatched",
                )
            async with serving(engine, fakes, current_item):
                await send_outcome(
                    engine,
                    identifier,
                    state="reviewing",
                    outcome="findings",
                    detail={"findings": [first("k1")], "finding": "k1"},
                )
                await until(
                    lambda: asyncio.sleep(0, fakes.calls_for("reviewing")),
                    lambda calls: len(calls) == 2,
                    "the second review dispatched",
                )
                await send_outcome(
                    engine,
                    identifier,
                    state="reviewing",
                    outcome="findings",
                    detail={"findings": [first("edge")], "finding": "edge"},
                )
                return await replayed_to_the_end(engine, identifier)

    ended = asyncio.run(scenario())
    assert (ended.status, ended.defect) == ("completed", None)
    assert all("recorded" not in call["detail"] for call in fakes.calls_for("reviewing"))
    assert fakes.states().count("fixing") == 2


def test_a_fix_answering_stuck_goes_to_a_decision_with_its_reason_and_no_change_does_not() -> None:
    """SY-DEC-034: the fixer ends the loop. stuck with a reason goes to the decision with that
    reason in the question's detail; the table never answers it itself, so a person is asked
    (escalated). A no-change round goes back to checking and on, with no decision."""
    why = "the fix needs a spec change"
    stuck = {"outcome": "stuck", "detail": {"head": "a" * 40, "reason": why}}
    red = {"outcome": "red", "detail": {"finding": "F-1"}}
    fakes = Fakes(
        script={
            "ITEM-1/checking": [red],
            "ITEM-1/fixing": [stuck],
            "ITEM-2/checking": [red, red],
            "ITEM-2/fixing": [{"outcome": "no-change", "detail": {"head": "b" * 40}}],
        }
    )

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            await k.idle_in(await k.start(), "escalated")
            return await k.result(await k.start("ITEM-2"))

    assert asyncio.run(scenario())["state"] == "merged"
    (asked,) = fakes.questions
    assert (asked["item"], asked["state"], asked["cause"], asked["outcome"]) == (
        "ITEM-1",
        "fixing",
        "outcome",
        "stuck",
    )
    assert asked["detail"]["reason"] == why
    assert decided(fakes) == [("fixing", "outcome", "escalate", "escalation")]
    assert decided(fakes, "ITEM-2") == []
    escalation = [e for e in fakes.events if e["item"] == "ITEM-1"][-1]
    assert escalation["detail"]["question"]["detail"]["reason"] == why  # what a person reads


def test_each_fix_call_carries_the_items_earlier_rounds_and_what_failed_after_each() -> None:
    """SY-DEC-034: a fix's call lists each earlier build and fix round (its outcome and head)
    with the finding after it and the failing check's output, or a review's findings."""
    red = {"outcome": "red", "detail": {"finding": "checks failed: test", "output": "E" * 3000}}
    fakes = Fakes(
        script={
            "building": [{"outcome": "built", "detail": {"head": "a" * 64}}],
            "checking": [red],
            "fixing": [{"outcome": "fixed", "detail": {"head": "b" * 100}}],
            "reviewing": [review(first("k1")), verify("1")],
        }
    )

    async def scenario() -> Any:
        async with kernel(fakes) as k:
            return await k.result(await k.start())

    assert asyncio.run(scenario())["state"] == "merged"
    first_fix, second_fix = fakes.calls_for("fixing")
    built = {"state": "building", "outcome": "built", "head": "a" * 64}
    after = {"finding": "checks failed: test", "output": "E" * 1000}  # bounded
    assert first_fix["history"] == [{**built, **after}]  # a sha256-length head, kept whole
    assert "start" not in first_fix["history"][0]  # the first round began from the base
    assert second_fix["history"][0] == {**built, **after}
    fixed = second_fix["history"][1]
    assert (fixed["state"], fixed["outcome"]) == ("fixing", "fixed")
    assert "head" not in fixed  # the fix's own head was no commit id, so none is recorded
    assert fixed["start"] == "a" * 64  # the head the fix round began from
    assert fixed["finding"] == "k1" and "k1 is wrong" in fixed["output"]


def test_a_workflow_on_the_version_6_table_replays_without_change_and_a_new_one_has_no_cap() -> (
    None
):
    """An item that started on version 6 and waits in a fix, on the code before SY-DEC-034,
    replays under the current code and keeps its rules: the same finding entering fixing again
    is its repeat-finding limit (a decision), and its fix calls carry no history. An item
    started now runs version 7: the same rounds go on with no decision, each fix seeing them."""
    red = {"outcome": "red", "detail": {"finding": "F-1"}}
    fakes = Fakes(
        script={"OLD/checking": [red, red], "OLD/fixing": [SILENT], "NEW/checking": [red, red]}
    )
    assert V6_TABLE.version == 6

    async def scenario() -> list[Recorded]:
        async with local_engine() as local:
            engine = local.engine
            async with serving(engine, fakes, item_v6):
                old = await start_item(engine, "OLD", tenant="acme", table=V6_TABLE)
                await until(
                    lambda: asyncio.sleep(0, fakes.calls_for("fixing")),
                    lambda calls: len(calls) == 1,
                    "the first fix dispatched",
                )
            async with serving(engine, fakes, current_item):
                await send_outcome(engine, old, state="fixing", outcome="fixed")
                new = await start_item(engine, "NEW", tenant="acme", table=verify_table())
                return [await replayed_to_the_end(engine, w) for w in (old, new)]

    ends = asyncio.run(scenario())
    assert [(r.status, r.defect) for r in ends] == [("completed", None), ("completed", None)]
    assert decided(fakes, "OLD") == [("fixing", "limit", "resume", "table")]
    assert all("history" not in c for c in fakes.calls_for("fixing") if c["item"] == "OLD")
    assert decided(fakes, "NEW") == []
    new_fixes = [c for c in fakes.calls_for("fixing") if c["item"] == "NEW"]
    assert [len(c["history"]) for c in new_fixes] == [1, 2]


# A round that changed nothing (version 8, SY-DEC-034's 2026-12-05 amendment), from two traces
# on pegasus. The heads stand for the real ones: D is d3168705 and E the head after a fix.
D, E, STALE, NEW = "d" * 40, "e" * 40, "3" * 40, "f" * 40
V7_TABLE = load((pathlib.Path(__file__).parent / "item_states_v7.toml").read_text())


def green(head: str) -> dict[str, Any]:
    return {"outcome": "green", "detail": {"head": head}}


def on(head: str, reply: dict[str, Any]) -> dict[str, Any]:
    return {**reply, "detail": {**reply["detail"], "head": head}}


def stopped_or_merged(fakes: Fakes, table: StateTable | None = None) -> str:
    """Run ITEM-1 until it is escalated or merged, and say which."""

    async def scenario() -> str:
        async with kernel(fakes, table) as k:
            await (k.start(table=table) if table else k.start())
            seen = await until(
                lambda: asyncio.sleep(0, fakes.states()),
                lambda states: states[-1:] in (["escalated"], ["merged"]),
                "escalated or merged",
            )
            return seen[-1]

    return asyncio.run(scenario())


def tracker_trace() -> Fakes:
    """sy-tracker-model-rule (#178): the verify round reports one recorded finding not fixed,
    one the fixer cannot fix; each fix pushes nothing, checking finds the same head green and
    the verify round reports the same finding again."""
    recorded = (first("integrator-legacy-dependency"), first("missing-predecessor-decision"))
    return Fakes(
        script={
            "checking": [green(D), green(E), *[green(E)] * 3],
            "reviewing": [on(D, review(*recorded)), *[on(E, verify("10"))] * 4],
            "fixing": [
                {"outcome": "fixed", "detail": {"head": E}},
                *[{"outcome": "no-change", "detail": {"head": E}}] * 3,
            ],
        }
    )


def review_trace() -> Fakes:
    """sy-review-verdict-recorded-36 (#170): the pull request keeps an old head while the
    branch moved, so each review answers moved and checking gives the same head back."""
    return Fakes(
        script={
            "checking": [green(D), *[green(STALE)] * 4],
            "reviewing": [on(D, review(first("k1"))), *[on(STALE, MOVED)] * 4],
            "fixing": [{"outcome": "fixed", "detail": {"head": NEW}}],
        }
    )


MOVED: dict[str, Any] = {"outcome": "moved", "detail": {}}


def test_a_fix_round_that_pushes_nothing_against_the_same_finding_stops_and_asks_a_person() -> None:
    """The fix pushed nothing, so the next review would read the head it already read: it is
    not dispatched. The item goes to the decision with the cause no-progress and the reason,
    and the table never answers that itself: escalated, a person asked."""
    fakes = tracker_trace()
    assert stopped_or_merged(fakes) == "escalated"
    assert [c["detail"].get("head") for c in fakes.calls_for("reviewing")] == [D, E]
    assert [c["detail"]["finding"] for c in fakes.calls_for("fixing")] == [
        "integrator-legacy-dependency",
        "missing-predecessor-decision",
    ]
    assert decided(fakes) == [("checking", "no-progress", "escalate", "escalation")]
    (asked,) = fakes.questions
    assert (asked["detail"]["head"], asked["outcome"]) == (E, "green")
    assert asked["detail"]["reason"].startswith(f"no progress: reviewing again on head {E}")
    escalation = fakes.events[-1]
    assert escalation["detail"]["question"]["cause"] == "no-progress"  # what a person reads
    assert fakes.states().count("reviewing") == 2  # no stay recorded for work never dispatched


def test_a_red_check_the_fixer_cannot_change_stops_on_the_same_head_whatever_failed() -> None:
    """A red check, a fix that pushes nothing, and a check red again on the same head (the same
    failure, or another): the second fix is not dispatched (checking itself still runs, where a
    head behind its base is brought up to date)."""
    red = {"outcome": "red", "detail": {"head": D, "finding": "checks failed: unit"}}
    other = {"outcome": "red", "detail": {"head": D, "finding": "checks failed: integration"}}
    fakes = Fakes(
        script={
            "checking": [red, other],
            "fixing": [{"outcome": "no-change", "detail": {"head": D}}, *[HAPPY["fixing"]] * 3],
        }
    )
    assert stopped_or_merged(fakes) == "escalated"
    assert len(fakes.calls_for("fixing")) == 1 and len(fakes.calls_for("checking")) == 2
    assert decided(fakes) == [("checking", "no-progress", "escalate", "escalation")]
    assert "checks failed: integration" in fakes.questions[0]["detail"]["reason"]
    assert fakes.states().count("fixing") == 1


def test_a_review_answered_moved_that_checking_gives_the_same_head_back_stops() -> None:
    fakes = review_trace()
    assert stopped_or_merged(fakes) == "escalated"
    assert [c["detail"].get("head") for c in fakes.calls_for("reviewing")] == [D, STALE]
    assert decided(fakes) == [("checking", "no-progress", "escalate", "escalation")]
    assert fakes.questions[0]["detail"]["head"] == STALE
    assert fakes.states().count("reviewing") == 2


def test_a_policy_cannot_answer_no_progress_back_into_the_loop() -> None:
    """A policy answer (recheck, say) to a no-progress decision would restart the same work on
    the same head: no-progress is always a person's, whatever answers it."""
    fakes = review_trace()
    fakes.decisions = [{"answer": "recheck", "reverse": "r"}] * 4
    assert stopped_or_merged(fakes) == "escalated"
    assert len(fakes.calls_for("reviewing")) == 2
    assert decided(fakes) == [("checking", "no-progress", "escalate", "escalation")]


def recheck_trace(*after: Reply, answers: Reply | None = None) -> tuple[Fakes, list[str]]:
    """sy-recheck-needs-new-input: a red on head D, a fix that leaves D unchanged, the same red
    on D, so no progress escalates; then an operator asks a recheck, and checking answers
    `after`. The shipped policy decides, or one that always gives `answers`. Returns the fakes
    and the item's states, run until it is escalated again or merged."""
    red = {"outcome": "red", "detail": {"finding": "checks failed: pr-tests"}}
    script: dict[str, list[Reply]] = {
        "checking": [on(D, red), on(D, red), *after],
        "fixing": [{"outcome": "no-change", "detail": {"head": D}}],
    }
    fakes = Ruled(script=script) if answers is None else Fakes(script, [answers] * 8)

    async def scenario() -> list[str]:
        async with kernel(fakes) as k:
            item = await k.start()
            await k.idle_in(item, "escalated")
            await send_request(
                k.engine, item, request_id="r1", answer="recheck", reason="", by=OPERATOR
            )
            return await until(
                lambda: asyncio.sleep(0, fakes.states()),
                lambda states: states.count("escalated") == 2 or states[-1:] == ["merged"],
                "escalated again or merged",
            )

    return fakes, asyncio.run(scenario())


def test_a_recheck_with_no_new_head_goes_to_a_person_and_one_on_a_new_head_rechecks() -> None:
    """A recheck asked when the head has not moved since the last failed check (still D, which
    a fix already left unchanged) is not a fix round on the old failure: the checks are looked
    at again, and their red on D takes the item to its decision, escalated to a person with the
    reason no new head. A recheck after a new head (a rebase, say) re-checks it and the fix goes
    on, as before."""
    red = {"outcome": "red", "detail": {"finding": "checks failed: pr-tests"}}
    stale, states = recheck_trace(on(D, red))
    assert states[-1] == "escalated"
    assert len(stale.calls_for("fixing")) == 1  # no fix round on the old failure
    asked = [(q["cause"], q["detail"].get("reason", "")) for q in stale.questions]
    assert [cause for cause, _ in asked] == ["no-progress", "request", "no-progress"]
    assert "no new head" not in asked[0][1]
    assert asked[2][1].startswith("no new head") and D in asked[2][1]
    assert [(a, s) for _, _, a, s in decided(stale)] == [
        ("escalate", "escalation"),
        ("recheck", "policy"),
        ("escalate", "escalation"),
    ]

    moved, states = recheck_trace(on(NEW, red))
    assert states[-1] == "merged"
    fixes = moved.calls_for("fixing")
    assert [c["detail"].get("head") for c in fixes] == [D, NEW]
    assert [q["cause"] for q in moved.questions] == ["no-progress", "request"]


def test_a_policy_cannot_answer_a_recheck_with_no_new_head_back_into_the_loop() -> None:
    """The decision a recheck with no new head reaches is the version-8 no-progress one: a
    policy that answers recheck to everything still has it go to a person, and no fix is
    dispatched on the old head again."""
    red = {"outcome": "red", "detail": {"finding": "checks failed: pr-tests"}}
    fakes, states = recheck_trace(on(D, red), answers={"answer": "recheck", "reverse": "r"})
    assert states[-1] == "escalated"
    assert len(fakes.calls_for("fixing")) == 1
    stops = [d for d in decided(fakes) if d[1] == "no-progress"]
    assert stops == [("checking", "no-progress", "escalate", "escalation")] * 2


def shipped_recheck(
    first: Reply, fixer: Reply, after: Reply, *, marked: bool = True, item: str = "ITEM-1"
) -> tuple[Fakes, list[str]]:
    """sy-recheck-needs-new-input on the shipped one-pass table, whose rules stop no round for
    no progress: checking answers `first` (a red), fixing-checks answers `fixer` (it goes to a
    decision a person answers), an operator asks a recheck, and checking answers `after`. A
    request sent as before the change (`marked` False) is one a history recorded then. Returns
    the fakes and the item's states, run until it is escalated again or merged."""
    fakes = Ruled(script={"checking": [first, after], "fixing-checks": [fixer]})
    table = shipped()

    async def scenario() -> list[str]:
        async with kernel(fakes, table) as k:
            identifier = await k.start(item, table=table)
            await k.idle_in(identifier, "escalated")
            if marked:
                await send_request(
                    k.engine, identifier, request_id="r1", answer="recheck", reason="", by=OPERATOR
                )
            else:  # the request as requestItemChange sent it before the change
                request = {"id": "r1", "answer": "recheck", "reason": "", "by": OPERATOR}
                await k.engine.signal(
                    identifier, INPUT_SIGNAL, {"kind": "request", "request": request}
                )
            return await until(
                lambda: asyncio.sleep(0, fakes.states()),
                lambda states: states.count("escalated") == 2 or states[-1:] == ["merged"],
                "escalated again or merged",
            )

    return fakes, asyncio.run(scenario())


UNIT = {"outcome": "red", "detail": {"finding": "checks failed: unit"}}
INTEGRATION = {"outcome": "red", "detail": {"finding": "checks failed: integration"}}
UNRELATED_FAILURE = {"outcome": "unrelated-failure", "detail": {"reason": "red on main too"}}
STUCK_FIX = {"outcome": "stuck", "detail": {"head": D, "reason": "cannot reproduce"}}


@pytest.mark.parametrize(
    ("fixer", "after"),
    [(UNRELATED_FAILURE, UNIT), (STUCK_FIX, UNIT), (STUCK_FIX, INTEGRATION)],
    ids=["unrelated-same-check", "stuck-same-check", "stuck-other-check"],
)
def test_on_the_shipped_table_a_recheck_with_no_new_head_goes_to_a_person(
    fixer: Reply, after: dict[str, Any]
) -> None:
    """On the shipped one-pass table (no progress rules on any state): a red on D, a fixer that
    answers unrelated-failure or stuck (a person's decision), an operator's recheck, and the
    checks red on D again, the same check or another: no second fix of D. The item goes to the
    no-progress decision, escalated, with a reason naming no new head."""
    fakes, states = shipped_recheck(on(D, UNIT), fixer, on(D, after))
    assert states[-1] == "escalated"
    assert len(fakes.calls_for("fixing-checks")) == 1
    asked = fakes.questions[-1]
    assert (asked["state"], asked["cause"], asked["outcome"]) == ("checking", "no-progress", "red")
    assert asked["detail"]["reason"].startswith(f"no new head: a recheck was asked, but head {D}")
    assert [d[1:] for d in decided(fakes)[-2:]] == [
        ("request", "recheck", "policy"),
        ("no-progress", "escalate", "escalation"),
    ]
    assert decided(fakes)[-1][0] == "checking"


def test_on_the_shipped_table_a_recheck_on_a_new_head_fixes_it_as_before() -> None:
    """A recheck after the head moved (a rebase, or a pipeline fix merged): the red on the new
    head is fixed, as before."""
    fakes, states = shipped_recheck(on(D, UNIT), UNRELATED_FAILURE, on(NEW, UNIT))
    assert states[-1] == "merged"
    assert [c["detail"].get("head") for c in fakes.calls_for("fixing-checks")] == [D, NEW]
    assert "no-progress" not in [q["cause"] for q in fakes.questions]


def test_a_recheck_recorded_before_the_change_replays_as_it_ran() -> None:
    """A recheck request without the mark (one an item's history recorded before this change)
    takes the path it took then: the red on the same head is fixed again, so a workflow whose
    history holds that fix replays under the new code (the same activity at the same place)."""
    fakes, states = shipped_recheck(on(D, UNIT), UNRELATED_FAILURE, on(D, UNIT), marked=False)
    assert states[-1] == "merged"
    assert [c["detail"].get("head") for c in fakes.calls_for("fixing-checks")] == [D, D]
    assert "no-progress" not in [q["cause"] for q in fakes.questions]


def test_a_recheck_whose_checks_pass_on_the_same_head_goes_on_to_review_and_merges() -> None:
    """A recheck holds only a failed check to a new head: one asked while a review runs, whose
    checks come back green on the same head (after an earlier red on it), goes on to the review
    and merges; no decision is escalated and no reason cites a failed check."""
    red = on(D, UNIT)
    fakes = Ruled(
        script={
            "checking": [red, green(D), green(D)],
            "fixing": [{"outcome": "no-change", "detail": {"head": D}}],
            "reviewing": [SILENT, {"outcome": "approved", "detail": {"head": D}}],
        }
    )

    async def scenario() -> str:
        async with kernel(fakes) as k:
            identifier = await k.start()
            await k.idle_in(identifier, "reviewing")
            await send_request(
                k.engine, identifier, request_id="r1", answer="recheck", reason="", by=OPERATOR
            )
            return str((await k.result(identifier))["state"])

    assert asyncio.run(scenario()) == "merged"
    assert [q["cause"] for q in fakes.questions] == ["request"]
    assert len(fakes.calls_for("checking")) == 3 and len(fakes.calls_for("fixing")) == 1


def test_rounds_that_move_the_head_go_on_and_a_version_7_item_keeps_its_rules() -> None:
    """Progress is not stopped: a review that moved, then a new head from checking, is reviewed;
    and an item started on version 7 runs the traces as before (no decision)."""
    fakes = Fakes(
        script={
            "checking": [green(D), green(E), green(NEW)],
            "reviewing": [on(D, review(first("k1"))), on(E, MOVED), on(NEW, verify("1"))],
            "fixing": [{"outcome": "fixed", "detail": {"head": E}}],
        }
    )
    assert stopped_or_merged(fakes) == "merged" and decided(fakes) == []
    assert V7_TABLE.version == 7
    for old in (tracker_trace(), review_trace()):
        old.script["reviewing"].append(on(STALE, verify("11", outcome="approved")))
        old.script["reviewing"].append(on(E, verify("11", outcome="approved")))
        assert stopped_or_merged(old, V7_TABLE) == "merged" and decided(old) == []


# The shipped table before builds carried the item's rounds (sy-item-layer-prior-attempts-v2):
# the same table with no history on building. An item pinned to it keeps it.
BUILD_COLD = (pathlib.Path(__file__).parent / "item_states_v9_build_cold.toml").read_text()


def _stopped_then_answered(
    table: StateTable, answer: str, *, said: str = "the fix needs the spec changed", reds: int = 1
) -> Fakes:
    """An item on `table`: built, checked red, its fix stuck; the stop answered `answer` by a
    person, after which every owner gives the happy reply."""
    red = {"outcome": "red", "detail": {"finding": "checks failed: test", "output": "E" * 30}}
    fakes = Fakes(
        script={
            "building": [{"outcome": "built", "detail": {"head": "a" * 40}}],
            "checking": [red] * reds,
            "fixing-checks": [{"outcome": "stuck", "detail": {"head": "b" * 40, "reason": said}}],
        }
    )

    async def scenario() -> Any:
        async with kernel(fakes, table) as k:
            identifier = await k.start(table=table)
            await k.idle_in(identifier, "escalated")
            fakes.decisions.append({"answer": answer, "reverse": "Send the item another answer."})
            await send_request(
                k.engine, identifier, request_id="r1", answer=answer, reason="go on", by=OPERATOR
            )
            return await k.result(identifier)

    assert asyncio.run(scenario())["state"] == "merged"
    return fakes


def test_a_rebuild_after_a_stuck_fix_and_a_restart_carries_the_recorded_rounds() -> None:
    """CASE 1: on the shipped table, the second build after a restart gets the rounds the
    recorder kept (the build, then the stuck fix with its reason) as its history; the first
    build had none. The restart answer itself is no round."""
    fakes = _stopped_then_answered(shipped(), "restart")
    first, second = fakes.calls_for("building")
    assert first["history"] == []
    built = {"state": "building", "outcome": "built", "head": "a" * 40}
    after = {"finding": "checks failed: test", "output": "E" * 30}
    stuck = {
        "state": "fixing-checks",
        "outcome": "stuck",
        "head": "b" * 40,
        "start": "a" * 40,
        "reason": "the fix needs the spec changed",
    }
    assert second["history"] == [{**built, **after}, stuck]
    assert "stuck" not in second["detail"]["outcomes"]  # a build gains no outcome


def test_a_continued_fix_carries_the_same_rounds_and_no_decision_entry() -> None:
    """CASE 2: building, checking red, a stuck fix, continue, the fix again: the second fix's
    history is the first's with the stuck round after it, in order; the answer adds nothing."""
    fakes = _stopped_then_answered(shipped(), "continue")
    first, second = fakes.calls_for("fixing-checks")
    assert len(fakes.calls_for("building")) == 1
    assert second["history"][: len(first["history"])] == first["history"]
    assert [(r["state"], r["outcome"]) for r in second["history"]] == [
        ("building", "built"),
        ("fixing-checks", "stuck"),
    ]


def test_an_item_pinned_to_the_earlier_table_rebuilds_without_history() -> None:
    """CASE 4: the earlier shipped table has no history on building: its rebuild after a
    restart is dispatched with no history key, as before; its fixes keep theirs."""
    table = load(BUILD_COLD)
    assert not table.state("building").history and shipped().state("building").history
    fakes = _stopped_then_answered(table, "restart")
    assert len(fakes.calls_for("building")) == 2
    assert all("history" not in c for c in fakes.calls_for("building"))
    assert fakes.calls_for("fixing-checks")[0]["history"]


def test_the_rounds_a_build_carries_stay_bounded_by_keep_and_said() -> None:
    """CASE 5: with keep = 2 a third round drops the oldest, and a stuck's reason longer than
    said is cut to said characters."""
    text = shipped_text().replace("keep = 20", "keep = 2").replace("said = 1000", "said = 12")
    assert "keep = 2\n" in text and "said = 12\n" in text
    fakes = _stopped_then_answered(load(text), "restart", said="r" * 40, reds=2)
    second = fakes.calls_for("building")[1]
    assert [(r["state"], r["outcome"]) for r in second["history"]] == [
        ("building", "built"),
        ("fixing-checks", "stuck"),
    ]
    assert second["history"][1]["reason"] == "r" * 12
    assert second["history"][0]["output"] == "E" * 12
    # The rebuild ends a third round, checked red: its fix sees only the last two.
    _, fix = fakes.calls_for("fixing-checks")
    assert [(r["state"], r["outcome"]) for r in fix["history"]] == [
        ("fixing-checks", "stuck"),
        ("building", "built"),
    ]


# sy-review-before-ci: a table whose build goes to its review first (building.built = reviewing)
# and whose approval goes to the checks the merge stay reads (reviewing.approved =
# checking-after-fix). CI runs once the review approved a head; a head built again after a
# review (planning, a rebuild) is reviewed whole, and no review brief names a CI result it was
# not given.
BUILT_A, FIXED_B = "a" * 40, "b" * 40


def review_first_table() -> StateTable:
    text = shipped_text()
    built = 'next = { built = "checking", '
    approved = 'next = { approved = "merging", '
    assert text.count(built) == 1 and text.count(approved) == 1
    text = text.replace(built, 'next = { built = "reviewing", ')
    return load(text.replace(approved, 'next = { approved = "checking-after-fix", '))


def review_brief(detail: Mapping[str, Any]) -> str:
    """The brief the lane's worker gives the reviewer for a reviewing stay's detail."""
    with lane.world() as w:
        w.launcher().launch(lane.call("ITEM-1", "reviewing", 1, detail=dict(detail)))
        data = w.cluster.get("configmap", job_name(lane.TENANT, "ITEM-1", 1))["data"]
    return str(json.loads(data[BRIEF_KEY])["text"])


def run_review_first(script: dict[str, list[Reply]], *, routes: bool) -> Fakes:
    fakes = Fakes(script=script)
    table = review_first_table()

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            done = await k.result(await k.start(table=table, merge_gate=routes))
            assert done["state"] == "merged", fakes.states()

    asyncio.run(scenario())
    return fakes


CI_STAYS = {"checking", "checking-after-fix"}


@pytest.mark.parametrize("routes", [False, True])
def test_case_1_a_build_is_reviewed_before_its_one_ci_run_and_merged(routes: bool) -> None:
    """CASE 1: build A, the review approves A, checks green on A, merged: one CI stay, after
    the review, and the merge stay names A as the approved head."""
    fakes = run_review_first(
        {
            "building": [{"outcome": "built", "detail": {"head": BUILT_A}}],
            "reviewing": [{"outcome": "approved", "detail": {"head": BUILT_A}}],
            "checking-after-fix": [
                {"outcome": "green", "detail": {"head": BUILT_A, "checks": ["test"]}}
            ],
        },
        routes=routes,
    )
    states = [s for s in fakes.states() if s not in ("decision",)]
    at = states.index("building")
    assert states[at:] == ["building", "reviewing", "checking-after-fix", "merging", "merged"]
    assert [s for s in states if s in CI_STAYS] == ["checking-after-fix"]
    (review,) = fakes.calls_for("reviewing")
    assert review["detail"]["recorded"] is None and "checks" not in review["detail"]
    text = review_brief(review["detail"])
    assert "Review the change on" in text and "CI found it green" not in text
    (merge,) = fakes.calls_for("merging")
    assert merge["detail"][APPROVED] == BUILT_A


def case_3_rebuilt_after_an_approval(routes: bool) -> Fakes:
    """CASE 3: the review approves A, checks are red, the fixer reports missing-dependency; the
    item plans again and builds B. B's review is a full one, not a verify round of A's record,
    and its brief names no CI result; B merges only after its approval and green checks."""
    red = {"head": BUILT_A, "finding": "checks failed: test", "failed": ["test"]}
    fakes = run_review_first(
        {
            "building": [
                {"outcome": "built", "detail": {"head": BUILT_A}},
                {"outcome": "built", "detail": {"head": FIXED_B}},
            ],
            "reviewing": [
                {"outcome": "approved", "detail": {"head": BUILT_A}},
                {"outcome": "approved", "detail": {"head": FIXED_B}},
            ],
            "checking-after-fix": [
                {"outcome": "red", "detail": red},
                {"outcome": "green", "detail": {"head": FIXED_B, "checks": ["test"]}},
            ],
            "fixing": [{"outcome": "missing-dependency", "detail": {"head": BUILT_A}}],
            "waiting": [{"outcome": "closed"}],
        },
        routes=routes,
    )
    states = fakes.states()
    assert states.count("building") == 2 and "planning" in states[states.index("fixing") :]
    first_review, rebuilt = fakes.calls_for("reviewing")
    assert first_review["detail"]["recorded"] is None
    assert rebuilt["detail"]["head"] == FIXED_B
    assert rebuilt["detail"]["recorded"] is None, rebuilt["detail"]  # full, not a verify round
    whole = rebuilt["detail"].get(policy.FULL_REVIEW)
    assert whole is True, rebuilt["detail"]  # reviewed whole: no baseline of A's approval
    text = review_brief(rebuilt["detail"])
    assert "A verify round" not in text and "Review the change on" in text
    assert "CI found it green" not in text
    (merge,) = fakes.calls_for("merging")
    assert merge["detail"][APPROVED] == FIXED_B
    at = states.index("building", states.index("planning", states.index("fixing")))
    assert states[at:] == ["building", "reviewing", "checking-after-fix", "merging", "merged"]
    return fakes


def test_case_3_a_head_built_again_after_an_approval_is_reviewed_whole_with_no_ci_claim() -> None:
    case_3_rebuilt_after_an_approval(routes=False)


def test_case_4_a_verify_round_reached_through_the_checks_names_the_ci_result_it_was_given() -> (
    None
):
    """CASE 4: a verify round reached through a fix's checks is told the CI result its stay
    carries (the green record), as before; a verify round given no CI result says so."""
    finding = {"key": "naming", "text": "naming is wrong"}
    green = {"head": FIXED_B, "checks": ["test"], "pull": 7}
    verify_detail = {"head": FIXED_B, "recorded": [finding], **green}
    text = review_brief(verify_detail)
    assert "A verify round of commit" in text and "CI found it green: ['test']" in text
    bare = review_brief({"head": FIXED_B, "recorded": [finding]})
    assert "A verify round of commit" in bare and "CI found it green" not in bare
    assert "no CI result on this commit was given to this review" in bare


def test_case_5_the_shipped_table_still_checks_before_its_review() -> None:
    """CASE 5: on the shipped table (building.built = checking) the build's checks run first,
    then the review, then the merge, as today."""
    fakes = Fakes()
    table = shipped()

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            done = await k.result(await k.start(table=table))
            assert done["state"] == "merged"

    asyncio.run(scenario())
    states = fakes.states()
    at = states.index("building")
    assert states[at:] == ["building", "checking", "reviewing", "merging", "merged"]


# The same cases through the lane runtime (sy-review-before-ci): the kernel service as its
# console script runs it, the real worker entry point running each Job, and the GitHub and
# Kubernetes stand-ins (tests/runtime_harness.py). What is asserted is what a reviewer is
# handed, when CI starts (a check run needs an open pull request), and which commit GitHub
# merges.
REVIEW_FIRST_PATH = [
    "planning",
    "admitted",
    "building",
    "reviewing",
    "checking-after-fix",
    "merging",
    "merged",
]


def review_first_text() -> str:
    text = shipped_text()
    text = text.replace('next = { built = "checking", ', 'next = { built = "reviewing", ')
    return text.replace(
        'next = { approved = "merging", ', 'next = { approved = "checking-after-fix", '
    )


@dataclass
class Reviewed:
    """What the world looked like when a review Job ended: its brief, and CI so far."""

    brief: dict[str, Any]
    pulls: int  # pull requests opened (CI runs on a pull request: .github/workflows/ci.yml)
    ci_heads: list[str]  # the commits CI had run on


def watch_reviews(w: Any) -> list[Reviewed]:
    seen: list[Reviewed] = []

    def ends(brief: dict[str, Any], text: str, status: int, agent: Any) -> Any:
        if brief["mode"] == "review":
            seen.append(Reviewed(brief, len(w.repo.pulls), list(w.repo.runs)))
        return text, status, agent

    w.ends = ends
    return seen


def merged_once(w: Any) -> str:
    """The one pull request's head, merged once, at the head every merge ask named."""
    (pull,) = w.repo.pulls
    assert pull.merged and pull.merges == 1
    assert {asked.body["sha"] for asked in w.fake.seen("pulls/merge")} == {pull.head}
    return str(pull.head)


@requires_postgres
def test_case_1_through_the_lane_runtime_ci_starts_only_after_the_review_approved(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1, end to end: the build pushes A and no pull request is opened, so no CI starts
    before the review; the reviewer is handed a full review naming no CI result; its approval
    opens the pull request, CI runs once, on A, and GitHub merges A."""
    from tests.runtime_harness import Service, drive, world

    async def scenario() -> None:
        async with world(tmp_path, adopted=review_first_text()) as w:
            seen = watch_reviews(w)
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states() == {"ITEM-1": "merged"}, "merged")
            finally:
                await service.kill()
            assert w.path("ITEM-1") == REVIEW_FIRST_PATH
            (review,) = seen
            assert (review.pulls, review.ci_heads) == (0, [])  # no CI before the review
            assert "recorded" not in review.brief and "since" not in review.brief
            assert "CI found it green" not in review.brief["text"]
            head = merged_once(w)
            assert list(w.repo.runs) == [head]  # one CI run, on the head merged

    asyncio.run(scenario())


@requires_postgres
def test_case_3_through_the_lane_runtime_a_rebuilt_head_is_reviewed_whole(
    tmp_path: pathlib.Path,
) -> None:
    rebuilt_head_through_the_lane_runtime(tmp_path)


def rebuilt_head_through_the_lane_runtime(tmp_path: pathlib.Path) -> None:
    """CASE 3, end to end: A is approved, CI is red on A, the fix reports a missing dependency;
    the item plans again and builds B. B's reviewer is handed a review of the whole change
    against the base, not only its diff since A: not a verify round, not the fix-only rule
    (which would drop its new findings), and no CI result; B's review approves it, CI is green
    on B, and GitHub merges B. The merge gate's routes are as the caller set them
    (tests/test_merge_gate_rollback.py runs this with them off and on)."""
    from sortyard.kernel.preflight import close_gap
    from sortyard.kernel.store import PgGapRegistry
    from tests.api_harness import WS
    from tests.runtime_harness import CHECK, Service, drive, world

    async def scenario() -> None:
        # The fixer of A's red checks finds a service missing (it is up by the next probe).
        actions = {"fix": "missing-once:repair.txt:service:cluster-api"}
        async with world(tmp_path, adopted=review_first_text(), actions=actions) as w:
            seen = watch_reviews(w)

            red: list[str] = []
            w.ci_held = True  # CI is the test's until A has its red run
            gaps = PgGapRegistry(w.connect)

            def red_on_a_then(done: str) -> bool:
                """CI is red on the first head it runs on (A), with a log naming the failure."""
                for pull in w.repo.pulls:
                    if not red and pull.open and not w.repo.runs.get(pull.head):
                        failed = {"title": "1 failed", "summary": "test_widget failed"}
                        log = b"FAILED tests/test_widget.py::test_counts\n"
                        w.fake.check(w.repo, pull.head, CHECK, "failure", output=failed, log=log)
                        red.append(pull.head)
                        w.ci_held = False
                return w.states()["ITEM-1"] in (done, "escalated")

            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: red_on_a_then("-") or bool(gaps.for_item(WS, "ITEM-1")),
                    "a gap",
                )
                assert w.states()["ITEM-1"] == "waiting"
                (gap,) = gaps.for_item(WS, "ITEM-1")
                await close_gap(w.engine, gaps, gap.id)  # the service is up
                await drive(w, service, lambda: red_on_a_then("merged"), "merged")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path.count("building") == 2 and "fixing" in path, path
            again = path.index("building", path.index("fixing"))
            assert path[again:] == REVIEW_FIRST_PATH[2:], path
            first_review, rebuilt = seen
            built_a = first_review.ci_heads == [] and first_review.pulls == 0
            assert built_a, first_review
            text = rebuilt.brief["text"]
            assert "recorded" not in rebuilt.brief  # not a verify round
            # Reviewed whole: the change against the base, not only its diff since A.
            assert "since" not in rebuilt.brief and f"git diff {red[0]}" not in text, text
            assert "A verify round" not in text and "CI found it green" not in text
            assert "rule fix-diff-review" not in text  # new findings still block
            assert "Review the change on" in text
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            reviews = [r for r in runs if r["from_state"] == "reviewing"]
            head = merged_once(w)
            # B's review approved B, CI was green on B, and GitHub merged B.
            assert reviews[-1]["state"] == "checking-after-fix", reviews  # approved
            assert reviews[-1]["detail"]["head"] == head, (reviews, head)
            assert len(red) == 1 and red[0] != head  # CI was red on A; B merged
            assert [c["conclusion"] for c in w.repo.runs[head]] == ["success"]

    asyncio.run(scenario())


# sy-rebuild-review-keeps-open-findings: a build that continues the branch with no commit
# returns built on the same head, and the review after it has recorded=None. That review is a
# full one, handed no finding to answer (a same-commit rebuild closes none: the reply side
# carries them forward); a new commit after an approval keeps #459's ordinary review of the
# diff since.
SECURITY_ON_A = {"key": "token-in-log", "kind": "security", "text": "the token is logged"}


def rebuilt_review(head: str, verdict: str, open_findings: list[dict[str, Any]]) -> dict[str, Any]:
    """The brief the launcher writes for a review of `head` (recorded=None: after a rebuild),
    the item's last verdict having been given on `verdict` with `open_findings` left open."""
    with lane.world() as w:
        w.verdicts["ITEM-1"] = verdict
        w.findings["ITEM-1"] = open_findings
        detail = {"head": head, "recorded": None}
        w.launcher().launch(lane.call("ITEM-1", "reviewing", 1, detail=detail))
        data = w.cluster.get("configmap", job_name(lane.TENANT, "ITEM-1", 1))["data"]
    return dict(json.loads(data[BRIEF_KEY]))


def test_case_5_a_same_head_rebuild_brief_names_no_finding_to_verify() -> None:
    """CASE 5: the review of the rebuilt A is a full review: no finding key, no ID, nothing to
    verify, no diff since, not a verify round."""
    brief = rebuilt_review(BUILT_A, BUILT_A, [SECURITY_ON_A])
    text = brief["text"]
    for absent in ("pinned", "since", "recorded", "earlier"):
        assert absent not in brief, brief
    assert "token-in-log" not in text and "verified" not in text, text
    assert "rule fix-diff-review" not in text and "Review the change on" in text


def test_case_1_through_the_workflow_the_same_head_is_reviewed_with_recorded_none() -> None:
    """CASE 1 through the interpreter (shipped table with built -> reviewing): the security
    finding on A, the fix's missing-dependency, the wait, the build returning built(A) again:
    the second review of A is dispatched with recorded=None, and the launcher hands it
    nothing to answer (above), and its approval is judged by the reply side, which keeps the
    finding open (tests/test_fix_diff_review.py; through Postgres below)."""
    fakes = Fakes(
        script={
            "building": [
                {"outcome": "built", "detail": {"head": BUILT_A}},
                {"outcome": "built", "detail": {"head": BUILT_A}},
            ],
            "reviewing": [
                {
                    "outcome": "findings",
                    "detail": {
                        "head": BUILT_A,
                        "finding": "token-in-log",
                        "findings": [SECURITY_ON_A],
                    },
                },
                {"outcome": "approved", "detail": {"head": BUILT_A}},
            ],
            "checking-after-fix": [
                {"outcome": "green", "detail": {"head": BUILT_A, "checks": ["test"]}}
            ],
            "fixing": [{"outcome": "missing-dependency", "detail": {"head": BUILT_A}}],
            "waiting": [{"outcome": "closed"}],
        }
    )
    table = review_first_table()

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            await k.result(await k.start(table=table))

    asyncio.run(scenario())
    reviews = fakes.calls_for("reviewing")
    assert len(reviews) >= 2, fakes.states()
    again = reviews[1]["detail"]
    assert again["head"] == BUILT_A and again.get("recorded") is None, again
    text = rebuilt_review(again["head"], BUILT_A, [SECURITY_ON_A])["text"]
    assert "token-in-log" not in text and "Review the change on" in text


def launched_review(
    call: Mapping[str, Any], before: Reply | None, *, result: Mapping[str, Any] | None = None
) -> tuple[dict[str, Any], Any]:
    """The brief the launcher writes for the reviewing stay the interpreter dispatched (`call`,
    as dispatched), the item's last verdict being the reply its review gave before (`before`,
    what the store records of it: its head, and its findings left open); with `result`, also
    the launcher's reply once that review's Job ends with it."""
    with lane.world() as w:
        if before is not None:
            said = before.get("detail") or {}
            w.verdicts["ITEM-1"] = said["head"]
            w.findings["ITEM-1"] = list(said.get("findings") or [])
        review = lane.call("ITEM-1", "reviewing", 1, detail=dict(call["detail"]))
        launcher = w.launcher()
        launcher.launch(review)
        data = w.cluster.get("configmap", job_name(lane.TENANT, "ITEM-1", 1))["data"]
        brief = dict(json.loads(data[BRIEF_KEY]))
        if result is None:
            return brief, None
        head = call["detail"]["head"]
        message = json.dumps({"head": head, **result}, separators=(",", ":"))
        w.cluster.finish(job_name(lane.TENANT, "ITEM-1", 1), message)
        return brief, launcher.observe(review)


def run_shipped(
    script: dict[str, list[Reply]], *, built_resets: bool = True, routes: bool = False
) -> Fakes:
    """`script` through the interpreter on the shipped table (it checks before its review),
    started with BUILT_RESETS as every item is since #459, or (`built_resets=False`) as an item
    started before it was."""
    fakes = Fakes(script=script)
    table = shipped()

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            if built_resets:
                identifier = await k.start(table=table, merge_gate=routes)
            else:
                identifier = current_item.workflow_id("acme", "ITEM-1")
                await k.engine.start(
                    current_item.ITEM_WORKFLOW,
                    identifier,
                    {
                        "item": "ITEM-1",
                        "tenant": "acme",
                        "risk_tier": "medium",
                        "table": to_record(table),
                        "decision_default": None,
                        current_item.MERGE_QUEUE: True,
                    },
                )
            await k.result(identifier)

    asyncio.run(scenario())
    return fakes


GREEN_A = {"outcome": "green", "detail": {"head": BUILT_A, "checks": ["test"]}}
GREEN_B = {"outcome": "green", "detail": {"head": FIXED_B, "checks": ["test"]}}
FOUND_ON_A: Reply = {
    "outcome": "findings",
    "detail": {"head": BUILT_A, "finding": "token-in-log", "findings": [SECURITY_ON_A]},
}


def test_case_3_a_new_commit_after_an_approval_keeps_the_ordinary_review_of_the_diff_since() -> (
    None
):
    """CASE 3 through the interpreter on the check-first table, its real reviewing dispatch
    handed to the launcher: A approved; the merge conflicts, the fix reports missing-dependency,
    the wait closes and the build continues to a new commit B. B's review is #459's ordinary
    review of the diff since A, not a fix-diff review and not a verify round."""
    approved_a: Reply = {"outcome": "approved", "detail": {"head": BUILT_A}}
    fakes = run_shipped(
        {
            "building": [
                {"outcome": "built", "detail": {"head": BUILT_A}},
                {"outcome": "built", "detail": {"head": FIXED_B}},
            ],
            "checking": [GREEN_A, GREEN_B],
            "reviewing": [approved_a, {"outcome": "approved", "detail": {"head": FIXED_B}}],
            "merging": [{"outcome": "conflict", "detail": {"head": BUILT_A}}],
            "fixing": [{"outcome": "missing-dependency", "detail": {"head": BUILT_A}}],
            "waiting": [{"outcome": "closed"}],
        }
    )
    states = fakes.states()
    assert states.count("building") == 2 and states[-1] == "merged", states
    first, rebuilt = fakes.calls_for("reviewing")
    assert first["detail"]["head"] == BUILT_A
    assert rebuilt["detail"]["head"] == FIXED_B
    assert rebuilt["detail"].get("recorded") is None, rebuilt["detail"]
    brief, _ = launched_review(rebuilt, approved_a)
    assert brief["since"] == BUILT_A and "earlier" not in brief, brief
    assert f"git diff {BUILT_A} HEAD" in brief["text"]
    assert "rule fix-diff-review" not in brief["text"] and "A verify round" not in brief["text"]


def test_case_3_a_fix_diff_review_of_a_new_commit_marks_the_findings_fixed_as_today() -> None:
    """CASE 3, the fix-diff review: a security finding on A, the fix commits B; the review of B
    the interpreter dispatches is handed A's finding (rule fix-diff-review, diff since A), and
    its approval marks the finding answered and approves B, as before."""
    fakes = run_shipped(
        {
            "building": [{"outcome": "built", "detail": {"head": BUILT_A}}],
            "checking": [GREEN_A],
            "reviewing": [FOUND_ON_A, {"outcome": "approved", "detail": {"head": FIXED_B}}],
            "fixing": [{"outcome": "fixed", "detail": {"head": FIXED_B}}],
            "checking-after-fix": [GREEN_B],
        },
        routes=True,  # the merge gate sends the head no review saw (B) to its review
    )
    first, fix_diff = fakes.calls_for("reviewing")
    assert first["detail"]["head"] == BUILT_A
    assert fix_diff["detail"]["head"] == FIXED_B, fix_diff["detail"]
    approve = {
        "outcome": "approved",
        "evidence": ["git diff: the token is no longer logged"],
        "acceptance": ["the item's tests pass"],
    }
    brief, reply = launched_review(fix_diff, FOUND_ON_A, result=approve)
    assert brief["since"] == BUILT_A, brief
    assert "rule fix-diff-review" in brief["text"] and "token-in-log" in brief["text"]
    assert reply["outcome"] == "approved", reply
    assert reply["detail"]["fix_diff"]["answered"] == [0], reply["detail"]


def test_case_4_an_item_started_before_built_resets_replays_as_it_ran() -> None:
    """CASE 4: the workflow definition is unchanged (the fix is the lane's), so an item started
    before BUILT_RESETS runs as it ran: its same-head rebuild after a security finding (the fix
    reports missing-dependency, the wait closes, the build returns built(A)) is dispatched as a
    verify round of the recorded finding, and the launcher writes a verify brief naming it.
    Histories of the old code replay under the new code."""
    fakes = run_shipped(
        {
            "building": [
                {"outcome": "built", "detail": {"head": BUILT_A}},
                {"outcome": "built", "detail": {"head": BUILT_A}},
            ],
            "checking": [GREEN_A, GREEN_A],
            "reviewing": [FOUND_ON_A, {"outcome": "approved", "detail": {"head": BUILT_A}}],
            "fixing": [{"outcome": "missing-dependency", "detail": {"head": BUILT_A}}],
            "waiting": [{"outcome": "closed"}],
        },
        built_resets=False,
    )
    states = fakes.states()
    assert states.count("building") == 2 and "planning" in states, states
    first, again = fakes.calls_for("reviewing")
    assert first["detail"].get("recorded") is None
    assert again["detail"]["head"] == BUILT_A
    recorded = again["detail"]["recorded"]  # a verify round of A's finding, as before #459
    assert [f["key"] for f in recorded] == ["token-in-log"], again["detail"]
    brief, _ = launched_review(again, FOUND_ON_A)
    assert brief["recorded"] == ["token-in-log"], brief
    assert "A verify round" in brief["text"] and "token-in-log" in brief["text"], brief["text"]
    test_a_workflow_started_on_the_old_code_replays_its_history_under_the_new_code()


@requires_postgres
@pytest.mark.parametrize("review_first", [False, True], ids=["shipped", "review-first"])
def test_case_1_through_the_lane_runtime_a_same_head_approval_leaves_the_finding_open(
    tmp_path: pathlib.Path, review_first: bool
) -> None:
    """CASE 1, end to end on Postgres, on the shipped table and on one whose build goes to the
    review first: the review finds a security problem on A; the fix reports a missing
    dependency; the wait closes; the build continues with no commit and returns built(A). The
    review of A is a full one handed no finding, and its approval (naming the finding
    'verified') closes nothing: A is not merged, and the item goes to a person
    (unanswered-after-fix) with the security finding open."""
    from sortyard.kernel.preflight import close_gap
    from sortyard.kernel.store import PgGapRegistry
    from tests.api_harness import WS
    from tests.runtime_harness import Service, drive, world

    async def scenario() -> None:
        actions = {
            "build": "commit-once:feature.txt",
            "fix": "missing-once:repair.txt:service:cluster-api",
            "review": "review-security-then-approve",
        }
        adopted = review_first_text() if review_first else None
        async with world(tmp_path, adopted=adopted, actions=actions) as w:
            seen = watch_reviews(w)
            gaps = PgGapRegistry(w.connect)
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            stopped = ("decision", "merged", "escalated", "withdrawn")
            try:
                await drive(w, service, lambda: bool(gaps.for_item(WS, "ITEM-1")), "a gap")
                assert w.states()["ITEM-1"] == "waiting"
                (gap,) = gaps.for_item(WS, "ITEM-1")
                await close_gap(w.engine, gaps, gap.id)  # the service is up
                await drive(
                    w,
                    service,
                    lambda: len(seen) == 2 and w.states()["ITEM-1"] in stopped,
                    "the second review's end",
                )
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path.count("building") == 2 and "fixing" in path, path
            assert w.states()["ITEM-1"] in ("decision", "escalated"), path  # a person
            assert not any(pull.merged for pull in w.repo.pulls)
            _, again = seen
            text = again.brief["text"]
            for absent in ("since", "recorded", "earlier", "pinned"):
                assert absent not in again.brief, again.brief
            assert "token-in-log" not in text and "verified" not in text, text
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            reviews = [r for r in runs if r["from_state"] == "reviewing"]
            assert reviews[0]["detail"]["head"] == reviews[-1]["detail"]["head"]  # built(A)
            held = reviews[-1]
            assert held["state"] == "decision", held
            assert held["detail"]["cause"] == "unanswered-after-fix", held
            assert [f["kind"] for f in held["detail"]["findings"]] == ["security"], held
            assert held["detail"]["fix_diff"]["answered"] == [], held
            with w.connect() as conn:  # the held finding as stored: unchanged, anchor kept
                stored = [
                    conn.execute(
                        "SELECT detail->'findings' FROM sortyard.item_run"
                        " WHERE item_id = 'ITEM-1' AND sequence = %s",
                        (r["sequence"],),
                    ).fetchall()[0][0]
                    for r in (reviews[0], held)
                ]
            (raised,), (kept,) = stored
            # The held copy is the stored finding with its opaque held ID (R9).
            assert re.fullmatch(r"h-r[0-9]+-i0", kept.pop("id")), stored
            assert kept == raised and kept["file"] == "feature.txt", stored
            assert kept.get("rule") == "R9", stored  # every stored field, the rule included

    asyncio.run(scenario())


@requires_postgres
@pytest.mark.parametrize("review_first", [False, True], ids=["shipped", "review-first"])
def test_case_2_through_the_lane_runtime_a_carried_finding_stays_open_on_the_item(
    tmp_path: pathlib.Path, review_first: bool
) -> None:
    """CASE 2, end to end on Postgres: as CASE 1 with a finding of no blocking kind. The review
    of the rebuilt A approves (naming the finding 'verified'); A merges, and the finding is
    carried forward unchanged (its kind and anchor kept), nothing marked answered, and the
    item's findings still count it open."""
    from sortyard.kernel.preflight import close_gap
    from sortyard.kernel.store import PgGapRegistry
    from tests.api_harness import WS
    from tests.runtime_harness import Service, drive, world

    async def scenario() -> None:
        actions = {
            "build": "commit-once:feature.txt",
            "fix": "missing-once:repair.txt:service:cluster-api",
            "review": "review-other-then-approve",
        }
        adopted = review_first_text() if review_first else None
        async with world(tmp_path, adopted=adopted, actions=actions) as w:
            seen = watch_reviews(w)
            gaps = PgGapRegistry(w.connect)
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            stopped = ("decision", "merged", "escalated", "withdrawn")
            try:
                await drive(w, service, lambda: bool(gaps.for_item(WS, "ITEM-1")), "a gap")
                assert w.states()["ITEM-1"] == "waiting"
                (gap,) = gaps.for_item(WS, "ITEM-1")
                await close_gap(w.engine, gaps, gap.id)  # the service is up
                await drive(
                    w,
                    service,
                    lambda: len(seen) == 2 and w.states()["ITEM-1"] in stopped,
                    "the second review's end",
                )
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path.count("building") == 2 and "fixing" in path, path
            assert w.states()["ITEM-1"] == "merged", path
            _, again = seen
            for absent in ("since", "recorded", "earlier", "pinned"):
                assert absent not in again.brief, again.brief
            assert "slow-loop" not in again.brief["text"], again.brief["text"]
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            reviews = [r for r in runs if r["from_state"] == "reviewing"]
            assert reviews[0]["detail"]["head"] == reviews[-1]["detail"]["head"]  # built(A)
            approval = max(reviews, key=lambda r: r["sequence"])
            assert approval["state"] in ("merging", "checking-after-fix"), runs
            assert approval["detail"]["fix_diff"]["answered"] == [], approval
            assert len(approval["detail"]["findings"]) == 1, approval  # redacted as served
            first = min(reviews, key=lambda r: r["sequence"])
            with w.connect() as conn:  # the carried finding as stored: unchanged, anchor kept
                stored = [
                    conn.execute(
                        "SELECT detail->'findings' FROM sortyard.item_run"
                        " WHERE item_id = 'ITEM-1' AND sequence = %s",
                        (r["sequence"],),
                    ).fetchall()[0][0]
                    for r in (first, approval)
                ]
            (raised,), (carried,) = stored
            assert re.fullmatch(r"h-r[0-9]+-i0", carried.pop("id")), stored
            assert carried == raised and carried["file"] == "feature.txt", stored
            assert carried.get("kind") in (None, "other"), carried
            assert carried["key"] == "slow-loop", carried
            found = w.api.ws("GET", "/items/ITEM-1/findings", "viewer").body
            assert found["open"] == 1, found
            assert found["rounds"][-1]["findings"] == [{"index": 0, "kind": None}], found
            assert found["rounds"][-1]["verdict"] == "approved", found

    asyncio.run(scenario())
