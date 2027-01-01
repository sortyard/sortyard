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
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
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
from sortyard.kernel.states import StateTable, load, shipped, shipped_text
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
# The table before SY-DEC-024, on which every reviewing stay is a full review.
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


def test_an_operator_withdraw_request_takes_an_item_from_any_state_to_withdrawn() -> None:
    """An operator withdraw request takes an item from any state to withdrawn and nothing
    drives it afterwards, on the shipped one-pass table."""
    table, parked = shipped(), PARKED_ONE_PASS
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


# SY-V3-CHURN-BOUNDED: the table answers a question once; the wait on a different answer is a
# person's to decide.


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


# The version 1 table, with its wait on a need cut to a few seconds: these histories are made
# on the engine's development server, whose clock is the wall clock.
V1_TABLE = old_table(
    (pathlib.Path(__file__).parent / "item_states_v1.toml")
    .read_text()
    .replace('otherwise = "24h"', 'otherwise = "3s"')
)


@asynccontextmanager
async def serving(
    engine: Engine, fakes: Fakes, code: Any, *tables: StateTable
) -> AsyncIterator[None]:
    """A worker running the item workflow of `code` (a module with `register`), with the owners
    of the verify-round table, the shipped one and `tables`."""
    states = [s for t in (verify_table(), shipped(), *tables) for s in t.states.values()]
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


def test_on_the_shipped_table_a_recheck_with_no_new_head_goes_to_a_person() -> None:
    """On the shipped one-pass table (no progress rules on any state): a red on D, a fixer that
    answers stuck (a person's decision), an operator's recheck, and the checks red on D again,
    another check: no second fix of D. The item goes to the
    no-progress decision, escalated, with a reason naming no new head."""
    fakes, states = shipped_recheck(on(D, UNIT), STUCK_FIX, on(D, INTEGRATION))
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


def _stopped_then_answered(table: StateTable, answer: str) -> Fakes:
    """An item on `table`: built, checked red, its fix stuck; the stop answered `answer` by a
    person, after which every owner gives the happy reply."""
    red = {"outcome": "red", "detail": {"finding": "checks failed: test", "output": "E" * 30}}
    fakes = Fakes(
        script={
            "building": [{"outcome": "built", "detail": {"head": "a" * 40}}],
            "checking": [red],
            "fixing-checks": [
                {
                    "outcome": "stuck",
                    "detail": {"head": "b" * 40, "reason": "the fix needs the spec changed"},
                }
            ],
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
