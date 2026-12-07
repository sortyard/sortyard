"""Acceptance (plan item G3, I116's stage, P9): the planning stage comes before the slot.

Before an item takes a lane slot, the shipped table's `planning` state (owner
`dependency-planner`, `sortyard.kernel.preflight.Planner`) resolves its needs (the dependency
set's defaults, what the item declares, what earlier work found it lacks) and its prerequisite
items, then lets it queue, holds it on a named need with a gap item for the set's resolver, or
asks a person about a need the set does not know.

The workflow, the shipped table, the planner, the gap registry and the engine are real (the
engine's test server, on its test clock). The probes and the item's needs and prerequisites are
strict fakes: they answer only what a test scripted and report any other call. The other owners
are plain functions. The prerequisite case also runs end to end: the kernel service, the API and
the scheduler on Postgres, GitHub and the cluster as the strict fakes (tests/runtime_harness.py).
"""

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from sortyard.engine import Engine, Registry
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel import policy as policies
from sortyard.kernel.capabilities import KINDS, Lane, Need
from sortyard.kernel.item import (
    INPUT_SIGNAL,
    Owner,
    register,
    send_outcome,
    start_item,
    workflow_id,
)
from sortyard.kernel.preflight import (
    PLANNER_OWNER,
    UNKNOWN_NEED,
    UNKNOWN_OPTIONS,
    Planner,
    ProbeResult,
    TaskNeeds,
    close_gap,
)
from sortyard.kernel.states import shipped
from sortyard.lane.worker import MISSING, outcome_of
from tests.gap_registry import InMemoryGapRegistry
from tests.pg import requires_postgres
from tests.test_preflight import DEFAULTS, DENIED, LANE, OK, SECRET, TENANT, until

Reply = Mapping[str, Any] | None
HAPPY: dict[str, Reply] = {
    "admitted": {"outcome": "dispatched"},
    "building": {"outcome": "built"},
    "checking": {"outcome": "green"},
    "reviewing": {"outcome": "approved"},
    "merging": {"outcome": "merged"},
    "escalated": None,
}
TO_MERGED = ["admitted", "building", "checking", "reviewing", "merging", "merged"]
SSH = "service:cluster-api"  # declared by the lane, found missing by a build


@dataclass
class World:
    findings: dict[str, ProbeResult] = field(default_factory=lambda: dict.fromkeys(DEFAULTS, OK))
    tasks: dict[str, tuple[str, ...]] = field(default_factory=dict)
    blocked: dict[str, tuple[str, ...]] = field(default_factory=dict)
    probed: list[str] = field(default_factory=list)
    unscripted: list[str] = field(default_factory=list)
    calls: list[Mapping[str, Any]] = field(default_factory=list)
    events: list[Mapping[str, Any]] = field(default_factory=list)
    questions: list[Mapping[str, Any]] = field(default_factory=list)
    replies: dict[str, list[Reply]] = field(default_factory=dict)

    def probe(self, need: Need, lane: Lane) -> ProbeResult:
        self.probed.append(need.text)
        if need.text not in self.findings:
            self.unscripted.append(f"probe {need.text}")
            raise AssertionError(need.text)
        return self.findings[need.text]

    def lookup(self, tenant: str, item: str) -> TaskNeeds:
        if tenant != TENANT or item not in self.tasks:
            self.unscripted.append(f"lookup {item}")
            raise AssertionError(item)
        return TaskNeeds(LANE, self.tasks[item])

    def prerequisites(self, tenant: str, item: str) -> tuple[str, ...]:
        return self.blocked.get(item, ())

    def owner(self, call: Mapping[str, Any]) -> Reply:
        self.calls.append(call)
        if call["state"] not in HAPPY:
            self.unscripted.append(f"owner {call['state']}")
            raise AssertionError(call["state"])
        scripted = self.replies.get(call["state"])
        return scripted.pop(0) if scripted else HAPPY[call["state"]]

    def decide(self, question: Mapping[str, Any]) -> Reply:
        """The shipped policy, with what a person's answer carries, as the runtime decides."""
        self.questions.append(question)
        reply = policies.shipped().decide(question)
        if reply is None:
            return None
        extra = policies.detail(question, reply["answer"])
        return reply if extra is None else {**reply, "detail": extra}

    def record(self, event: Mapping[str, Any]) -> None:
        self.events.append(event)

    def states(self, item: str) -> list[str]:
        return [e["state"] for e in self.events if e["item"] == item]

    def entered(self, item: str, state: str) -> list[Mapping[str, Any]]:
        return [e for e in self.events if e["item"] == item and e["state"] == state]

    def dispatches(self, item: str, state: str) -> int:
        return sum(1 for c in self.calls if c["item"] == item and c["state"] == state)


@dataclass
class Kernel:
    engine: Engine
    world: World
    gaps: InMemoryGapRegistry

    async def start(self, item: str, *needs: str) -> None:
        self.world.tasks[item] = needs
        await start_item(self.engine, item, tenant=TENANT)  # the shipped table

    async def idle_in(self, item: str, state: str) -> None:
        async def read() -> tuple[bool, list[str]]:
            recorded = await self.engine.recorded(workflow_id(TENANT, item))
            return recorded.idle, self.world.states(item)

        await until(read, lambda s: s[0] and s[1][-1:] == [state], f"{item} idle in {state}")

    async def result(self, item: str) -> Any:
        return await asyncio.wait_for(self.engine.result(workflow_id(TENANT, item)), 60)


@asynccontextmanager
async def kernel(world: World) -> AsyncIterator[Kernel]:
    gaps = InMemoryGapRegistry()
    owners: dict[str, Owner] = {
        s.owner: world.owner for s in shipped().states.values() if s.owner is not None
    }
    planner = Planner(
        prerequisites=world.prerequisites,
        lookup=world.lookup,
        probes=dict.fromkeys(KINDS, world.probe),
        gaps=gaps,
    )
    owners.update(planner.owners())
    registry = Registry()
    register(registry, owners=owners, decide=world.decide, record=world.record)
    async with time_skipping_engine() as skipping:
        worker = asyncio.create_task(skipping.engine.run_worker(registry))
        try:
            yield Kernel(skipping.engine, world, gaps)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


def test_the_shipped_table_plans_before_the_slot_and_replaces_preflight() -> None:
    """Planning is the initial state, holds no slot and leads to the queue; preflight is gone."""
    table = shipped()
    assert table.initial == "planning"
    planning = table.state("planning")
    assert planning.owner == PLANNER_OWNER and planning.release
    assert planning.next == {
        "ready": "admitted",
        "prerequisite": "admitted",
        "gap": "waiting",
        UNKNOWN_NEED: "decision",
    }
    assert "preflight" not in table.states
    assert table.state("admitted").next == {"dispatched": "building"}
    assert table.state("waiting").release and table.state("waiting").next == {"closed": "planning"}
    for work in ("building", "fixing", "fixing-checks"):
        assert table.state(work).next[MISSING] == "waiting"
    decision = table.state("decision")
    assert decision.answers[UNKNOWN_NEED] == UNKNOWN_OPTIONS
    assert UNKNOWN_NEED in decision.not_by_table["outcomes"]


def test_an_item_with_a_failing_probe_waits_on_that_named_need_holds_no_slot_and_returns_to_planning_when_the_gap_item_closes() -> (  # noqa: E501
    None
):
    """An item with a failing probe waits on that named need, holds no slot, and returns to
    planning when the gap item closes."""
    world = World()
    world.findings[SECRET] = DENIED

    async def scenario() -> Any:
        async with kernel(world) as k:
            await k.start("ITEM-1", SECRET)
            await k.idle_in("ITEM-1", "waiting")
            (gap,) = k.gaps.all()
            assert (gap.need, gap.resolver, gap.items) == (SECRET, "platform", ("ITEM-1",))
            # No slot was asked for or held: the scheduler was never dispatched, and both stays
            # give the slot back (the record step frees any that was held).
            assert world.dispatches("ITEM-1", "admitted") == 0
            assert [e["releases"] for e in world.events] == [True, True]
            waiting = world.entered("ITEM-1", "waiting")[0]
            assert (waiting["from_state"], waiting["outcome"]) == ("planning", "gap")
            assert waiting["detail"]["need"] == SECRET and waiting["detail"]["gaps"] == [gap.id]
            world.findings[SECRET] = OK  # the resolver provided it
            await close_gap(k.engine, k.gaps, gap.id)
            return await k.result("ITEM-1")

    result = asyncio.run(scenario())
    assert result["state"] == "merged"
    assert world.unscripted == [] and world.questions == []
    assert world.states("ITEM-1") == ["planning", "waiting", "planning", *TO_MERGED]
    # Planned again: every need probed again after the gap closed, then the item queued.
    assert world.probed.count(SECRET) == 2
    replanned = world.entered("ITEM-1", "planning")[1]
    assert (replanned["from_state"], replanned["outcome"]) == ("waiting", "closed")


def test_an_item_whose_prerequisite_has_not_merged_queues_behind_it_and_is_released_when_it_does() -> (  # noqa: E501
    None
):
    """An item whose prerequisite has not merged queues behind it and is released when it does
    (the planner's part: it names the prerequisite and queues; the scheduler's grant is the
    end-to-end test below)."""
    world = World()
    world.blocked["ITEM-2"] = ("ITEM-1",)
    world.replies["admitted"] = [None]  # the scheduler grants nothing while ITEM-1 is open

    async def scenario() -> Any:
        async with kernel(world) as k:
            await k.start("ITEM-2")
            await k.idle_in("ITEM-2", "admitted")
            queued = world.entered("ITEM-2", "admitted")[0]
            assert (queued["from_state"], queued["outcome"]) == ("planning", "prerequisite")
            assert queued["detail"]["prerequisites"] == ["ITEM-1"]
            assert world.dispatches("ITEM-2", "building") == 0
            await send_outcome(
                k.engine, workflow_id(TENANT, "ITEM-2"), state="admitted", outcome="dispatched"
            )
            return await k.result("ITEM-2")

    assert asyncio.run(scenario())["state"] == "merged"
    assert world.states("ITEM-2") == ["planning", *TO_MERGED]
    assert world.unscripted == []


def test_a_need_the_set_does_not_know_produces_one_decision_with_the_options_add_to_set_re_scope_or_proceed() -> (  # noqa: E501
    None
):
    """A need the set does not know produces one decision with the options add-to-set,
    re-scope or proceed; nothing is probed, and a person's answer is checked against them."""
    world = World()
    unknown = ["secret:NOT_IN_THE_SET", "service:not-in-the-set"]

    async def scenario() -> None:
        async with kernel(world) as k:
            await k.start("ITEM-3", *unknown)
            await k.idle_in("ITEM-3", "escalated")
            # One decision: the table never answers it itself, so a person is asked.
            (question,) = world.questions[:1]
            assert (question["state"], question["outcome"]) == ("planning", UNKNOWN_NEED)
            assert question["detail"]["needs"] == unknown
            assert question["detail"]["options"] == list(UNKNOWN_OPTIONS)
            cause = policies.cause_of(question)
            assert policies.offered(shipped().state("decision").answers, cause) == UNKNOWN_OPTIONS
            assert world.probed == [] and k.gaps.all() == ()
            # add-to-set: the item waits, holding no slot, on a gap item per need for the set's
            # resolver; closed, it is planned again.
            # As requestItemChange sends a checked answer (D3).
            request = {
                "id": "r1",
                "answer": "add-to-set",
                "reason": "the set should have them",
                "by": {"role": "operator"},
                "via": policies.CHECKED,
            }
            await k.engine.signal(
                workflow_id(TENANT, "ITEM-3"),
                INPUT_SIGNAL,
                {"kind": "request", "request": request},
            )
            await k.idle_in("ITEM-3", "waiting")
            assert sorted(g.need for g in k.gaps.all()) == sorted(unknown)
            assert all(g.resolver == "platform" for g in k.gaps.all())

    asyncio.run(scenario())
    assert world.states("ITEM-3") == ["planning", "decision", "escalated", "decision", "waiting"]
    assert len(world.questions) == 2  # the planner's, and the person's answer to it
    assert world.unscripted == []
    asked = {"cause": "request", "request": {}}
    for answer in UNKNOWN_OPTIONS:  # each is granted to an operator by the shipped policy
        assert policies.grants(policies.shipped(), asked, answer, "operator")


def test_a_need_found_during_a_build_returns_the_item_to_the_same_wait() -> None:
    """A need found during a build returns the item to the same wait: a gap item for that need,
    no slot held, and back to planning (which probes it) when the gap item closes."""
    world = World()
    world.findings[SSH] = OK
    found = {"outcome": MISSING, "detail": {"need": SSH, "output": "connection refused"}}
    world.replies["building"] = [found]

    async def scenario() -> Any:
        async with kernel(world) as k:
            await k.start("ITEM-4")
            await k.idle_in("ITEM-4", "waiting")
            (gap,) = k.gaps.all()
            assert (gap.need, gap.output, gap.items) == (SSH, "connection refused", ("ITEM-4",))
            waiting = world.entered("ITEM-4", "waiting")[0]
            assert (waiting["from_state"], waiting["outcome"]) == ("building", MISSING)
            assert waiting["releases"] is True  # the slot the build held is given back
            await close_gap(k.engine, k.gaps, gap.id)
            return await k.result("ITEM-4")

    assert asyncio.run(scenario())["state"] == "merged"
    assert world.states("ITEM-4") == [
        "planning",
        "admitted",
        "building",
        "waiting",
        "planning",
        *TO_MERGED,
    ]
    assert world.probed.count(SSH) == 1  # the need the build found is probed when planned again
    assert world.unscripted == []


def test_a_worker_reports_a_missing_dependency_only_to_a_stay_that_takes_it() -> None:
    """The worker's termination message carries the need and what it saw; a stay whose table
    does not take the outcome (an item on an older table) is never answered it."""
    head = "a" * 40
    message = f'{{"outcome": "{MISSING}", "head": "{head}", "need": "tool:ssh", "output": "no"}}'
    takes = {"outcomes": sorted(shipped().state("building").next)}
    assert outcome_of("building", message, 0.0, takes) == {
        "outcome": MISSING,
        "detail": {"head": head, "need": "tool:ssh", "output": "no"},
    }
    assert outcome_of("building", message, 0.0, {"outcomes": ["built"]}) is None
    assert outcome_of("building", message, 0.0, None) is None


@requires_postgres
def test_end_to_end_an_item_queues_behind_its_prerequisite_and_is_released_when_it_merges(
    tmp_path: pathlib.Path,
) -> None:
    """End to end on the shipped table: the kernel service plans B, which is blocked by A; B
    queues (no build) while A is held mid-build, and is built and merged after A merges."""
    from tests.runtime_harness import Service, drive, world

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            assert w.admit("A").status == 201
            assert w.admit("B", blocked_by=["A"]).status == 201
            w.held.add("A")
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("A") == "building", "A building")
                await drive(w, service, lambda: w.states().get("B") == "admitted", "B queued")
                for _ in range(3):  # B stays queued while A is open
                    await service.run_pass()
                    await w.turn()
                assert w.states()["B"] == "admitted"
                assert [brief["item"] for brief in w.ran] == []
                planned = next(e for e in w.timeline("B") if e["transition"]["to"] == "admitted")
                assert planned["transition"]["from"] == "planning"
                w.held.clear()
                await drive(
                    w, service, lambda: set(w.states().values()) == {"merged"}, "both merged"
                )
            finally:
                await service.kill()
            assert w.path("A")[:2] == ["planning", "admitted"]
            assert w.path("B")[:3] == ["planning", "admitted", "building"]
            # B's build ran after A's work was done.
            items = [brief["item"] for brief in w.ran]
            assert items.index("B") > max(i for i, item in enumerate(items) if item == "A")

    asyncio.run(scenario())
