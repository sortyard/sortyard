"""The planner of the planning stage (plan item G3, I116's stage, P9), on the item workflow.

The user flows are tests/test_planning_stage.py, through the kernel service; these are the
planner's own cases, on the engine's test server with scripted owners.

Before an item takes a lane slot, the shipped table's `planning` state (owner
`dependency-planner`, `sortyard.kernel.preflight.Planner`) resolves its needs (the lane file's
defaults, what the item declares, what earlier work found it lacks) and its prerequisite items,
then lets it queue, holds it on a named need with a gap item for the lane's resolver, or asks a
person about a need the lane file does not declare. An item admitted under the table with
preflight keeps it (replayed from the code of its day).

The workflow, the shipped table, the planner, the gap registry and the engine are real (the
engine's test server, on its test clock). The probes and the item's needs and prerequisites are
strict fakes: they answer only what a test scripted and report any other call. The other owners
are plain functions.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import pathlib
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from sortyard.api import handlers
from sortyard.engine import Engine, Registry
from sortyard.engine.testing import local_engine, time_skipping_engine
from sortyard.kernel import admission
from sortyard.kernel import item as current_item
from sortyard.kernel import policy as policies
from sortyard.kernel.capabilities import KINDS, Lane, Need
from sortyard.kernel.item import (
    INPUT_SIGNAL,
    NEED,
    Owner,
    register,
    send_outcome,
    start_item,
    workflow_id,
)
from sortyard.kernel.preflight import (
    CHECKER_OWNER,
    PLANNER_OWNER,
    UNKNOWN_NEED,
    UNKNOWN_OPTIONS,
    Planner,
    ProbeResult,
    TaskNeeds,
    close_gap,
)
from sortyard.kernel.states import load, planned_queue, plans, shipped
from sortyard.lane.worker import MISSING, outcome_of
from tests import item_v9_preflight
from tests.gap_registry import InMemoryGapRegistry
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
        if call["state"] not in HAPPY and not self.replies.get(call["state"]):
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


UNKNOWN = ["secret:NOT_IN_THE_SET", "service:not-in-the-set"]


async def asked_unknown(k: Kernel, item: str) -> Mapping[str, Any]:
    """Start `item` with needs the lane file does not declare; the one decision it is asked."""
    await k.start(item, *UNKNOWN)
    await k.idle_in(item, "escalated")
    # One decision: the table never answers it itself, so a person is asked.
    (question,) = k.world.questions
    assert (question["state"], question["outcome"]) == ("planning", UNKNOWN_NEED)
    assert question["detail"]["needs"] == UNKNOWN
    assert question["detail"]["options"] == list(UNKNOWN_OPTIONS)
    assert question["detail"]["finding"] == f"the lane file does not declare {', '.join(UNKNOWN)}"
    cause = policies.cause_of(question)
    assert policies.offered(shipped().state("decision").answers, cause) == UNKNOWN_OPTIONS
    # Every need the lane file declares was probed first (and passed); the others never are.
    assert k.world.probed and not set(UNKNOWN) & set(k.world.probed)
    assert k.gaps.all() == ()
    return question


async def answer(k: Kernel, item: str, given: str, reason: str) -> None:
    """A person's answer, as requestItemChange sends a checked one (D3)."""
    request = {
        "id": "r1",
        "answer": given,
        "reason": reason,
        "by": {"role": "operator"},
        "via": policies.CHECKED,
    }
    await k.engine.signal(
        workflow_id(TENANT, item), INPUT_SIGNAL, {"kind": "request", "request": request}
    )


def test_a_need_the_lane_file_does_not_declare_produces_one_decision_and_add_to_set_files_a_gap_item_for_the_lane_file_change() -> (  # noqa: E501
    None
):
    """A need the lane file does not declare produces one decision with the options
    add-to-set, re-scope and proceed; nothing is probed. add-to-set adopts nothing (dependency
    sets come from the lane file only, audit S2): the item waits, holding no slot, on a gap item
    per need naming the lane-file change, for the lane's resolver."""
    world = World()

    async def scenario() -> None:
        async with kernel(world) as k:
            await asked_unknown(k, "ITEM-3")
            await answer(k, "ITEM-3", "add-to-set", "the lane should declare them")
            await k.idle_in("ITEM-3", "waiting")
            gaps = k.gaps.all()
            assert sorted(g.need for g in gaps) == sorted(UNKNOWN)
            for gap in gaps:
                assert gap.resolver == LANE.resolver and gap.items == ("ITEM-3",)
                assert f"change the lane capability file of {LANE.name} to declare" in gap.output
                assert "nothing is adopted" in gap.output
            waiting = world.entered("ITEM-3", "waiting")[0]
            assert waiting["releases"] is True
            # Nothing was adopted: the item's needs are still read from the same lane file.
            assert "secret:NOT_IN_THE_SET" not in {n.text for n in LANE.defaults}

    asyncio.run(scenario())
    assert world.states("ITEM-3") == ["planning", "decision", "escalated", "decision", "waiting"]
    assert len(world.questions) == 2  # the planner's, and the person's answer to it
    assert world.dispatches("ITEM-3", "admitted") == 0
    assert world.unscripted == []
    asked = {"cause": "request", "request": {}}
    for option in UNKNOWN_OPTIONS:  # each is granted to an operator by the shipped policy
        assert policies.grants(policies.shipped(), asked, option, "operator")


def test_a_need_the_lane_file_does_not_declare_answered_proceed_queues_the_item_without_it() -> (
    None
):
    """proceed: the item queues for a slot without the need (nothing is probed, no gap item),
    and is built and merged."""
    world = World()

    async def scenario() -> Any:
        async with kernel(world) as k:
            await asked_unknown(k, "ITEM-5")
            await answer(k, "ITEM-5", "proceed", "it does not need them")
            result = await k.result("ITEM-5")
            assert k.gaps.all() == ()
            return result

    assert asyncio.run(scenario())["state"] == "merged"
    assert world.states("ITEM-5") == ["planning", "decision", "escalated", "decision", *TO_MERGED]
    assert not set(UNKNOWN) & set(world.probed) and world.unscripted == []
    assert world.entered("ITEM-5", "admitted")[0]["from_state"] == "decision"
    assert world.dispatches("ITEM-5", "admitted") == 1  # it took a slot only then


def test_a_need_the_lane_file_does_not_declare_answered_re_scope_builds_with_the_persons_words_after_the_queue() -> (  # noqa: E501
    None
):
    """re-scope: a person's words for the work go to the build (the item had no review), and
    it takes a slot through the queue first, as it holds none while planned."""
    world = World()

    async def scenario() -> Any:
        async with kernel(world) as k:
            await asked_unknown(k, "ITEM-6")
            await answer(k, "ITEM-6", "re-scope", "drop the cluster part")
            return await k.result("ITEM-6")

    assert asyncio.run(scenario())["state"] == "merged"
    assert world.states("ITEM-6") == ["planning", "decision", "escalated", "decision", *TO_MERGED]
    (build,) = [c for c in world.calls if c["item"] == "ITEM-6" and c["state"] == "building"]
    assert build["detail"]["direction"] == "drop the cluster part"
    assert world.dispatches("ITEM-6", "admitted") == 1  # the queue granted the slot
    assert not set(UNKNOWN) & set(world.probed) and world.unscripted == []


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


def test_a_fix_stopped_by_an_undeclared_need_and_answered_re_scope_goes_on_with_its_findings() -> (
    None
):
    """A fix of a security finding finds a need the lane file does not declare; once its gap
    item closes, planning asks about it and a person answers re-scope: the fix the answer starts
    is handed the review's findings with the person's words, so a blocking finding is never
    dropped (it must be answered again, and one not settled comes back to a person)."""
    world = World()
    grave = {"key": "k1", "kind": "security", "text": "a token reaches the log"}
    review = {"outcome": "findings", "detail": {"finding": "k1", "findings": [grave]}}
    world.replies["reviewing"] = [review]
    undeclared = UNKNOWN[0]
    found = {"outcome": MISSING, "detail": {"need": undeclared, "output": "no such secret"}}
    world.replies["fixing"] = [found, None]

    async def scenario() -> None:
        async with kernel(world) as k:
            await k.start("ITEM-7")
            await k.idle_in("ITEM-7", "waiting")
            (gap,) = k.gaps.all()
            assert gap.need == undeclared
            await close_gap(k.engine, k.gaps, gap.id)
            await k.idle_in("ITEM-7", "escalated")
            assert world.questions[-1]["outcome"] == UNKNOWN_NEED
            await answer(k, "ITEM-7", "re-scope", "leave the secret out")
            await until(
                lambda: asyncio.sleep(0, world.dispatches("ITEM-7", "fixing")),
                lambda n: n == 2,
                "the fix the answer started",
            )

    asyncio.run(scenario())
    first, second = [c for c in world.calls if c["item"] == "ITEM-7" and c["state"] == "fixing"]
    assert first["detail"]["findings"] == [grave]
    assert second["detail"]["findings"] == [grave]
    assert second["detail"]["direction"] == "leave the secret out"
    assert world.states("ITEM-7")[-2:] == ["admitted", "fixing"]  # through the queue


def test_add_to_set_after_a_closed_gap_for_the_same_need_opens_a_gap_item_for_the_lane_file() -> (
    None
):
    """A build found an undeclared need and its gap item closed with the need still undeclared;
    planning asks, and add-to-set opens a new gap item for the lane-file change (the closed one
    does not stand for it) and the item waits on it, instead of being asked again."""
    world = World()
    undeclared = UNKNOWN[0]
    found = {"outcome": MISSING, "detail": {"need": undeclared, "output": "no such secret"}}
    world.replies["building"] = [found]

    async def scenario() -> None:
        async with kernel(world) as k:
            await k.start("ITEM-8")
            await k.idle_in("ITEM-8", "waiting")
            (closed,) = k.gaps.all()
            await close_gap(k.engine, k.gaps, closed.id)
            await k.idle_in("ITEM-8", "escalated")
            await answer(k, "ITEM-8", "add-to-set", "declare it")
            await k.idle_in("ITEM-8", "waiting")
            opened = [g for g in k.gaps.all() if g.open]
            assert [(g.need, g.items) for g in opened] == [(undeclared, ("ITEM-8",))]
            assert opened[0].id != closed.id and "lane capability file" in opened[0].output

    asyncio.run(scenario())
    assert world.states("ITEM-8")[-2:] == ["decision", "waiting"]
    assert sum(1 for q in world.questions if q["outcome"] == UNKNOWN_NEED) == 1


def test_a_failing_declared_need_is_probed_and_waited_on_before_an_undeclared_one_is_asked() -> (
    None
):
    """A failing lane default and an undeclared need together: the default's probe fails and the
    item waits on its gap item; no question is asked, so no answer can let it past the default."""
    world = World()
    failing = DEFAULTS[0]
    world.findings[failing] = DENIED

    async def scenario() -> None:
        async with kernel(world) as k:
            await k.start("ITEM-9", UNKNOWN[0])
            await k.idle_in("ITEM-9", "waiting")
            (gap,) = k.gaps.all()
            assert gap.need == failing

    asyncio.run(scenario())
    assert world.questions == [] and UNKNOWN[0] not in world.probed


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


#: The shipped table before this change, with preflight (as an item admitted under it carries it).
PREFLIGHT_TABLE = load(
    (pathlib.Path(__file__).parent / "item_states_v9_preflight.toml").read_text()
)


@asynccontextmanager
async def serving(engine: Engine, world: World, gaps: InMemoryGapRegistry, code: Any) -> Any:
    """A worker running the item workflow of `code`, with every owner of the preflight table and
    of the shipped one, as the lane runtime registers them (the preflight's checker included)."""
    tables = (PREFLIGHT_TABLE, shipped())
    owners: dict[str, Owner] = {
        s.owner: world.owner for t in tables for s in t.states.values() if s.owner is not None
    }
    planner = Planner(
        prerequisites=world.prerequisites,
        lookup=world.lookup,
        probes=dict.fromkeys(KINDS, world.probe),
        gaps=gaps,
    )
    owners.update({**planner.owners(), CHECKER_OWNER: planner.check})
    registry = Registry()
    code.register(registry, owners=owners, decide=world.decide, record=world.record)
    worker = asyncio.create_task(engine.run_worker(registry))
    try:
        yield
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


def replay_an_item_admitted_under_preflight() -> None:
    """Replay: an item admitted before this change, on the table with preflight and the code of
    its day (`tests/item_v9_preflight.py`), waits on a failing probe's gap item. The current code
    takes it over: its history replays without a defect, and it goes on through preflight (no
    planning stage) as it would have, to merged."""
    assert "preflight" in PREFLIGHT_TABLE.states and "planning" not in PREFLIGHT_TABLE.states
    world = World()
    world.findings[SECRET] = DENIED
    world.tasks["OLD"] = (SECRET,)
    gaps = InMemoryGapRegistry()

    async def scenario() -> Any:
        async with local_engine() as local:
            engine = local.engine
            identifier = workflow_id(TENANT, "OLD")
            async with serving(engine, world, gaps, item_v9_preflight):
                await start_item(engine, "OLD", tenant=TENANT, table=PREFLIGHT_TABLE)
                await until(
                    lambda: asyncio.sleep(0, (world.states("OLD"), gaps.all())),
                    lambda seen: seen[0][-1:] == ["waiting"] and len(seen[1]) == 1,
                    "OLD waiting on its gap item",
                )
            # The current code takes the item from here, replaying what the old code recorded.
            async with serving(engine, world, gaps, current_item):
                world.findings[SECRET] = OK
                (gap,) = gaps.all()
                await close_gap(engine, gaps, gap.id)
                return await until(
                    lambda: engine.recorded(identifier),
                    lambda r: r.status != "running" or r.defect is not None,
                    "the workflow to end or fail its replay",
                )

    ended = asyncio.run(scenario())
    assert (ended.status, ended.defect) == ("completed", None)
    assert world.states("OLD") == [
        "admitted",
        "preflight",
        "waiting",
        "preflight",
        "building",
        "checking",
        "reviewing",
        "merging",
        "merged",
    ]
    assert world.probed.count(SECRET) == 2
    assert world.unscripted == [] and world.questions == []


#: A valid table whose initial state is preflight, before the queue: no planning stage.
PREFLIGHT_FIRST = load(
    (pathlib.Path(__file__).parent / "item_states_v9_preflight.toml")
    .read_text()
    .replace(
        '[states.admitted]\ninitial = true\nqueue = true\nowner = "scheduler"\nlimit = "none"\n'
        'default = "none"\nreason = "queued"\nnext = { dispatched = "preflight" }',
        '[states.admitted]\nqueue = true\nowner = "scheduler"\nlimit = "none"\n'
        'default = "none"\nreason = "queued"\nnext = { dispatched = "building" }',
    )
    .replace(
        '[states.preflight]\nowner = "capability-checker"',
        '[states.preflight]\ninitial = true\nowner = "capability-checker"',
    )
    .replace(
        'next = { ready = "building", gap = "waiting" }',
        'next = { ready = "admitted", gap = "waiting" }',
    )
)


def test_only_a_planning_stage_routes_queued_work_past_the_initial_state() -> None:
    """Work a decision sends through the queue goes to the queue a planning stage leads to on
    the shipped table, and to the initial state, as it always did, on any table without one:
    a preflight-first table, or the preflight table (whose initial state is the queue)."""
    assert PREFLIGHT_FIRST.initial == "preflight"
    assert planned_queue(PREFLIGHT_FIRST) is None and not plans(PREFLIGHT_FIRST)
    assert planned_queue(PREFLIGHT_TABLE) is None and not plans(PREFLIGHT_TABLE)
    queue = planned_queue(shipped())
    assert queue is not None and queue.name == "admitted" and plans(shipped())


def test_a_preflight_first_table_sends_a_re_scoped_build_back_through_preflight() -> None:
    """Replay of the routing: on a valid table whose initial state is preflight, a person's
    re-scope answered while the item is queued sends the build through preflight again (its
    initial state), as before G3, never straight to the queue."""
    world = World()
    world.tasks["PF"] = ()
    world.replies["admitted"] = [None]  # queued: no grant, so the person's answer comes first
    gaps = InMemoryGapRegistry()

    async def scenario() -> Any:
        async with local_engine() as local, serving(local.engine, world, gaps, current_item):
            await start_item(local.engine, "PF", tenant=TENANT, table=PREFLIGHT_FIRST)
            await until(
                lambda: asyncio.sleep(0, world.dispatches("PF", "admitted")),
                lambda n: n == 1,
                "PF queued",
            )
            request = {
                "id": "r1",
                "answer": "re-scope",
                "reason": "smaller",
                "by": {"role": "operator"},
                "via": policies.CHECKED,
            }
            await local.engine.signal(
                workflow_id(TENANT, "PF"), INPUT_SIGNAL, {"kind": "request", "request": request}
            )
            return await asyncio.wait_for(local.engine.result(workflow_id(TENANT, "PF")), 60)

    assert asyncio.run(scenario())["state"] == "merged"
    assert world.states("PF")[:6] == [
        "preflight",
        "admitted",
        "decision",
        "preflight",
        "admitted",
        "building",
    ]


def test_admission_leaves_an_undeclared_need_to_a_planning_stage_only() -> None:
    """A well-formed need the lane file does not declare is the planning stage's question: the
    shipped table admits it; a table without a planning stage refuses it, as before; a malformed
    need and a repository the lane does not declare are refused on both."""

    class Conn:
        def execute(self, sql: str, params: Any = ()) -> Any:
            class Found:
                def fetchone(self) -> Any:
                    return (1,)

                def fetchall(self) -> Any:
                    return []

            return Found()

    spec = {
        "outcome": "it works",
        "runner": "platform",
        "acceptance": [{"test": "tests/test_x.py", "name": "x"}],
    }

    def reasons(table: Any, **over: Any) -> list[str]:
        fields: dict[str, Any] = {
            "tenant": TENANT,
            "item": "ITEM-1",
            "project": "proj-a",
            "title": "t",
            "lane": LANE.name,
            "repository": "walwarden/app",
            "spec": spec,
            **over,
        }
        found = admission.check(
            Conn(),  # type: ignore[arg-type]
            {LANE.name: LANE},
            admission.Admission(**fields),
            table,
        )
        return [reason.split(":")[0] for reason in found]

    assert reasons(shipped(), needs=(UNKNOWN[0],)) == []
    assert reasons(None, needs=(UNKNOWN[0],)) == []  # the shipped table, when none is given
    assert reasons(PREFLIGHT_TABLE, needs=(UNKNOWN[0],)) == ["undeclared-need"]
    assert reasons(shipped(), needs=("secret:",)) == ["malformed-need"]
    assert reasons(shipped(), repository="walwarden/elsewhere") == ["undeclared-need"]


def test_a_worker_s_missing_need_is_a_need_and_an_item_read_withholds_any_but_a_name() -> None:
    """A worker's missing-dependency names a need of the lane file's kinds (what Need.parse
    takes), whatever its shape: a long program name or a dated path is a need, and sends the
    item to its wait. Free text is no outcome. An item read serves a stored need only in the
    shape of a name and withholds anything else, a bare credential-shaped value among them."""
    head = "a" * 40
    takes = {"outcomes": sorted(shipped().state("building").next)}

    def reported(need: Any) -> Any:
        message = json.dumps({"outcome": MISSING, "head": head, "need": need, "output": "x"})
        return outcome_of("building", message, 0.0, takes)

    bare = "q8ZxV2mN7pL4kR9tW3yB6cD1"  # a synthetic bare credential value
    for valid in (
        "tool:ssh",
        "credential:DEPLOY_KEY",
        "tool:configurationgenerator",
        "data:/var/lib/tool/2026-12-08/output-v2",
        f"tool:{bare}",
    ):
        found = reported(valid)
        assert found is not None and found["detail"]["need"] == valid, valid
    for text in (
        bare,
        "secret:token=hunter2",
        "tool:ssh please use password hunter2",
        "",
        "tool:" + "a" * 300,
    ):
        assert reported(text) is None, text
    served = handlers.redacted(
        {
            "need": "tool:configurationgenerator",
            "needs": ["data:/var/lib/tool/2026-12-08/output-v2"],
        }
    )
    assert served == {"need": handlers.NEED_WITHHELD, "needs": [handlers.NEED_WITHHELD]}
    served = handlers.redacted(
        {"need": f"tool:{bare}", "needs": ["tool:ssh", bare], "question": {"need": NEED}}
    )
    assert served == {
        "need": handlers.NEED_WITHHELD,
        "needs": ["tool:ssh", handlers.NEED_WITHHELD],
        "question": {"need": NEED},
    }


async def _planned(
    planner: Planner, item: str, dispatch: int, added: list[str] | None = None
) -> Mapping[str, Any]:
    call: dict[str, Any] = {
        "tenant": TENANT,
        "item": item,
        "state": "planning",
        "dispatch": dispatch,
    }
    if added:
        call["added"] = added  # the gap items an add-to-set's wait named (the workflow's ledger)
    return await asyncio.to_thread(planner.plan, call)


def _planner(world: World, gaps: InMemoryGapRegistry) -> Planner:
    return Planner(
        prerequisites=world.prerequisites,
        lookup=world.lookup,
        probes=dict.fromkeys(KINDS, world.probe),
        gaps=gaps,
    )


def test_a_need_a_build_found_is_still_asked_about_on_a_retry_and_after_a_declared_gap_closes() -> (
    None
):
    """The gap item of an undeclared need a build found is the record that the item lacks it:
    planning keeps the item linked to it, so a retry of the same planning dispatch asks about it
    again, and so does planning again after a failing declared need's gap item closes."""
    world = World()
    gaps = InMemoryGapRegistry()
    planner = _planner(world, gaps)
    undeclared = UNKNOWN[0]
    world.tasks["ITEM-10"] = ()
    found = gaps.open_or_link(
        tenant=TENANT, lane=LANE.name, need=undeclared, resolver="platform", output="x",
        item="ITEM-10",
    )  # fmt: skip
    gaps.close(found.id)

    async def scenario() -> None:
        first = await _planned(planner, "ITEM-10", 5)
        again = await _planned(planner, "ITEM-10", 5)  # the engine retried the step
        for planned in (first, again):
            assert planned["outcome"] == UNKNOWN_NEED and planned["detail"]["needs"] == [undeclared]
        # A declared need fails as well: the item waits on its gap item, and still lacks the
        # undeclared one when that gap item closes.
        world.tasks["ITEM-10"] = (SECRET,)
        world.findings[SECRET] = DENIED
        held = await _planned(planner, "ITEM-10", 7)
        assert held["outcome"] == "gap" and held["detail"]["needs"] == [SECRET]
        (opened,) = [gap for gap in gaps.all() if gap.open]
        gaps.close(opened.id)
        world.findings[SECRET] = OK
        back = await _planned(planner, "ITEM-10", 9)
        assert back["outcome"] == UNKNOWN_NEED and back["detail"]["needs"] == [undeclared]

    asyncio.run(scenario())
    assert undeclared not in world.probed and world.unscripted == []


def test_an_add_to_set_wait_whose_own_gap_item_closed_untold_returns_to_planning() -> None:
    """add-to-set opens a gap item for the lane-file change; when it closes and the close is not
    told (or the wait is dispatched again), the wait returns the item to planning instead of
    opening another. A closed gap item from before the answer does not stand for it."""
    world = World()
    gaps = InMemoryGapRegistry()
    planner = _planner(world, gaps)
    undeclared = UNKNOWN[0]
    world.tasks["ITEM-11"] = ()
    before = gaps.open_or_link(
        tenant=TENANT, lane=LANE.name, need=undeclared, resolver="platform", output="x",
        item="ITEM-11",
    )  # fmt: skip
    gaps.close(before.id)
    question = {
        "cause": "request",
        "request": {"id": "r9", "answer": "add-to-set", "via": policies.CHECKED},
        "detail": {"need": NEED, "question": {"outcome": UNKNOWN_NEED, "detail": {
            "lane": LANE.name, "need": undeclared, "needs": [undeclared]}}},
    }  # fmt: skip
    detail = policies.detail(question, "add-to-set")
    assert detail is not None and "(request r9)" in detail["output"]
    call = {"tenant": TENANT, "item": "ITEM-11", "state": "waiting", "detail": detail}
    waits = planner.wait(call)  # it waits, on the gap item opened for this answer alone
    (own,) = [gap for gap in gaps.all() if gap.open]
    assert own.id != before.id and own.items == ("ITEM-11",)
    assert waits == {"gaps": [own.id]}
    assert planner.wait(call) == waits  # a retry while it is open opens nothing more
    gaps.close(own.id)  # closed, and the close never reached the item
    replied = planner.wait(call)
    assert replied is not None and replied["outcome"] == "closed"
    assert len(gaps.all()) == 2  # no replacement was opened


def test_a_fix_stopped_by_an_undeclared_need_and_re_scoped_carries_only_what_the_answer_carries() -> (  # noqa: E501
    None
):
    """re-scope of an undeclared need's question carries the findings requestItemChange chose by
    the new scope (`carries`, their places), and none when it chose none: the fix it starts is
    handed no finding the new scope left out."""
    grave = {"key": "k1", "kind": "security", "file": "docs/leak.md", "text": "a token"}
    inside = {"key": "k2", "file": "src/app.py", "text": "in scope"}
    outside = {"key": "k3", "file": "docs/guide.md", "text": "out of scope"}
    undeclared = UNKNOWN[0]

    def run(carries: list[int]) -> list[Mapping[str, Any]]:
        world = World()
        review = {"outcome": "findings",
                  "detail": {"finding": "k1", "findings": [grave, inside, outside]}}  # fmt: skip
        world.replies["reviewing"] = [review]
        found = {"outcome": MISSING, "detail": {"need": undeclared, "output": "no such secret"}}
        world.replies["fixing"] = [found, None]

        async def scenario() -> None:
            async with kernel(world) as k:
                await k.start("ITEM-12")
                await k.idle_in("ITEM-12", "waiting")
                (gap,) = k.gaps.all()
                await close_gap(k.engine, k.gaps, gap.id)
                await k.idle_in("ITEM-12", "escalated")
                request = {"id": "r1", "answer": "re-scope", "reason": "src only",
                           "by": {"role": "operator"}, "via": policies.CHECKED,
                           "carries": carries}  # fmt: skip
                await k.engine.signal(
                    workflow_id(TENANT, "ITEM-12"),
                    INPUT_SIGNAL,
                    {"kind": "request", "request": request},
                )
                await until(
                    lambda: asyncio.sleep(0, world.dispatches("ITEM-12", "fixing")),
                    lambda n: n == 2,
                    "the fix the answer started",
                )

        asyncio.run(scenario())
        fixes = [c for c in world.calls if c["item"] == "ITEM-12" and c["state"] == "fixing"]
        assert fixes[1]["detail"]["direction"] == "src only"
        return list(fixes[1]["detail"]["findings"])

    assert run([0, 1]) == [grave, inside]
    assert run([]) == []


def test_a_table_whose_planner_does_not_ask_about_an_undeclared_need_is_refused() -> None:
    """A planning stage that does not lead unknown-need to a decision cannot ask a person: the
    loader refuses the table, and admission would refuse an undeclared need on it (`plans`)."""
    from dataclasses import replace

    text = (pathlib.Path(current_item.__file__).parent / "item_states.toml").read_text()
    cut = text.replace(', unknown-need = "decision" }', " }", 1)
    assert cut != text
    try:
        load(cut)
    except ValueError as error:
        assert "unknown-need" in str(error)
    else:
        raise AssertionError("the loader took a planner that cannot ask")
    table = shipped()
    planning = table.state("planning")
    without = {k: v for k, v in planning.next.items() if k != UNKNOWN_NEED}
    states = {**table.states, "planning": replace(planning, next=without)}
    assert plans(table) and not plans(replace(table, states=states))


def test_a_need_answered_proceed_is_not_asked_again_when_a_later_wait_sends_the_item_back_to_planning() -> (  # noqa: E501
    None
):
    """A person answered proceed for the needs the lane file does not declare. The build then
    runs out of model capacity: the item waits, and that wait ends at its own limit (no old gap
    item ends it early). Planned again, the item is not asked the same question again: it goes
    on without the needs to merged."""
    import time

    from sortyard.kernel.preflight import capacity_wait

    world = World()
    world.replies["building"] = [
        # No reset given: an hour's wait, of which a few seconds are left.
        {"outcome": "capacity", "detail": capacity_wait(None, time.time() - 3597)},
        {"outcome": "built"},
    ]

    async def scenario() -> Any:
        async with kernel(world) as k:
            await asked_unknown(k, "ITEM-20")
            await answer(k, "ITEM-20", "proceed", "it does not need them")
            return await k.result("ITEM-20")

    assert asyncio.run(scenario())["state"] == "merged"
    assert len(world.questions) == 2  # the question, and the person's answer: nothing more
    states = world.states("ITEM-20")
    assert states[states.index("waiting") :] == ["waiting", "planning", *TO_MERGED], states
    assert not set(UNKNOWN) & set(world.probed)
    assert world.unscripted == []


def test_a_capacity_wait_is_not_ended_by_an_old_closed_gap_item() -> None:
    """The item is still linked to the closed gap item of a need a worker found; a later wait
    on model capacity is judged by its own need, so it waits for its limit."""
    import time

    from sortyard.kernel.preflight import capacity_wait

    world = World()
    gaps = InMemoryGapRegistry()
    planner = _planner(world, gaps)
    old = gaps.open_or_link(
        tenant=TENANT, lane=LANE.name, need=UNKNOWN[0], resolver="platform", output="x",
        item="ITEM-21",
    )  # fmt: skip
    gaps.close(old.id)
    detail = {"head": "a" * 40, **capacity_wait(None, time.time())}
    call = {"tenant": TENANT, "item": "ITEM-21", "state": "waiting", "detail": detail}
    assert planner.wait(call) is None


def test_planning_after_one_of_two_add_to_set_gap_items_closes_waits_on_the_other() -> None:
    """One add-to-set answer opened a gap item for each of two needs. One closes (the lane file
    now declares that need): planning again probes it, and waits on the other's open gap item
    instead of asking a second decision about a need whose lane-file change is asked for."""
    world = World()
    gaps = InMemoryGapRegistry()
    planner = _planner(world, gaps)
    first, second = UNKNOWN
    world.tasks["ITEM-22"] = (first, second)
    question = {
        "cause": "request",
        "request": {"id": "r7", "answer": "add-to-set", "via": policies.CHECKED},
        "detail": {"need": NEED, "question": {"outcome": UNKNOWN_NEED, "detail": {
            "lane": LANE.name, "need": first, "needs": [first, second]}}},
    }  # fmt: skip
    detail = policies.detail(question, "add-to-set")
    assert detail is not None
    call = {"tenant": TENANT, "item": "ITEM-22", "state": "waiting", "detail": detail}
    waits = planner.wait(call)  # it waits, and names the gap items the answer asked for
    opened = {gap.need: gap for gap in gaps.all()}
    assert waits == {"gaps": [opened[first].id, opened[second].id]}
    assert set(opened) == {first, second}
    gaps.close(opened[first].id)
    # The lane file now declares the first need (its secret), which the probe finds.
    secrets = (*LANE.secrets, first.removeprefix("secret:"))
    declared = dataclasses.replace(LANE, secrets=secrets)
    world.findings[first] = OK

    def lookup(tenant: str, item: str) -> TaskNeeds:
        return TaskNeeds(declared, world.tasks[item])

    planner = Planner(
        prerequisites=world.prerequisites,
        lookup=lookup,
        probes=dict.fromkeys(KINDS, world.probe),
        gaps=gaps,
    )
    planned = asyncio.run(_planned(planner, "ITEM-22", 4, waits["gaps"]))
    assert planned["outcome"] == "gap", planned
    assert planned["detail"]["needs"] == [second]
    assert planned["detail"]["gaps"] == [opened[second].id]
    assert first in world.probed and second not in world.probed
    waited = {"tenant": TENANT, "item": "ITEM-22", "state": "waiting", "detail": planned["detail"]}
    assert planner.wait(waited) is None  # its gap item is open
    gaps.close(opened[second].id)
    assert planner.wait(waited) == {
        "outcome": "closed",
        "detail": {"closed_gaps": [opened[second].id]},
    }


def test_add_to_set_joining_a_gap_item_a_build_opened_tells_the_resolver_of_the_lane_file_change() -> (  # noqa: E501
    None
):
    """A build found a need missing and opened its gap item; a person then answers add-to-set
    for it. The item joins the open gap item, and the gap item's output now carries the request
    to change the lane file, after what the build reported."""
    world = World()
    gaps = InMemoryGapRegistry()
    planner = _planner(world, gaps)
    need = UNKNOWN[1]
    world.tasks["ITEM-23"] = ()
    built = {"tenant": TENANT, "item": "ITEM-23", "state": "waiting",
             "detail": {"need": need, "output": "connection refused"}}  # fmt: skip
    assert planner.wait(built) is None
    (gap,) = gaps.all()
    assert gap.output == "connection refused"
    question = {
        "cause": "request",
        "request": {"id": "r8", "answer": "add-to-set", "via": policies.CHECKED},
        "detail": {"need": NEED, "question": {"outcome": UNKNOWN_NEED, "detail": {
            "lane": LANE.name, "need": need, "needs": [need]}}},
    }  # fmt: skip
    detail = policies.detail(question, "add-to-set")
    assert detail is not None
    call = {"tenant": TENANT, "item": "ITEM-23", "state": "waiting", "detail": detail}
    assert planner.wait(call) == {"gaps": [gap.id]}
    assert planner.wait(call) == {"gaps": [gap.id]}  # again: told once
    (joined,) = gaps.all()
    assert joined.id == gap.id and joined.open
    assert joined.output.startswith("connection refused\n")
    assert joined.output.count("(request r8)") == 1 and "lane capability file" in joined.output


def test_an_open_add_to_set_request_is_waited_on_before_another_need_is_asked_about() -> None:
    """One add-to-set answer opened a gap item for each of two needs. The first closes while
    the lane file still does not declare it: planning waits on the second's open lane-file
    change instead of asking about the first, so no proceed for the first lets the item past
    the second's pending request. When that closes too, one question names both."""
    world = World()
    gaps = InMemoryGapRegistry()
    planner = _planner(world, gaps)
    first, second = UNKNOWN
    world.tasks["ITEM-24"] = (first, second)
    question = {
        "cause": "request",
        "request": {"id": "r10", "answer": "add-to-set", "via": policies.CHECKED},
        "detail": {"need": NEED, "question": {"outcome": UNKNOWN_NEED, "detail": {
            "lane": LANE.name, "need": first, "needs": [first, second]}}},
    }  # fmt: skip
    detail = policies.detail(question, "add-to-set")
    assert detail is not None
    call = {"tenant": TENANT, "item": "ITEM-24", "state": "waiting", "detail": detail}
    waits = planner.wait(call)  # it waits, and names the gap items the answer asked for
    opened = {gap.need: gap for gap in gaps.all()}
    assert waits == {"gaps": [opened[first].id, opened[second].id]}
    gaps.close(opened[first].id)  # the lane file still does not declare it
    planned = asyncio.run(_planned(planner, "ITEM-24", 4, waits["gaps"]))
    assert planned["outcome"] == "gap", planned
    assert planned["detail"]["needs"] == [second]
    assert planned["detail"]["gaps"] == [opened[second].id]
    gaps.close(opened[second].id)
    asked = asyncio.run(_planned(planner, "ITEM-24", 5, waits["gaps"]))
    assert asked["outcome"] == UNKNOWN_NEED, asked
    assert asked["detail"]["needs"] == [first, second]
    assert first not in world.probed and second not in world.probed


def test_a_probe_gap_item_of_a_need_the_lane_file_dropped_does_not_hold_back_the_question() -> None:
    """A probe failed on a need and opened its gap item; the lane file then stops declaring
    that need while the gap item is still open. Nobody asked for a lane-file change, so
    planning asks a person (add-to-set, re-scope, proceed) instead of waiting on the old gap."""
    world = World()
    gaps = InMemoryGapRegistry()
    planner = _planner(world, gaps)
    dropped = UNKNOWN[0]
    world.tasks["ITEM-25"] = (dropped,)
    probe_gap = gaps.open_or_link(
        tenant=TENANT, lane=LANE.name, need=dropped, resolver="platform",
        output="probe: connection refused", item="ITEM-25",
    )  # fmt: skip
    planned = asyncio.run(_planned(planner, "ITEM-25", 2))
    assert planned["outcome"] == UNKNOWN_NEED, planned
    assert planned["detail"]["needs"] == [dropped]
    assert planned["detail"]["options"] == list(UNKNOWN_OPTIONS)
    assert dropped not in world.probed
    assert probe_gap.id in [gap.id for gap in gaps.for_item(TENANT, "ITEM-25")]
