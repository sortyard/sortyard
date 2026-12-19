"""Acceptance (SY-V3-LANE-RUNTIME): the scheduler dispatches in link order, within the lane's
slot count.

The scheduler, admission and the ledger are real, on a fresh Postgres; items move as their
workflow would move them (the record step's own database call). Nothing is faked: the
scheduler's only inputs are rows.
"""

from __future__ import annotations

import asyncio
import pathlib
import random
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from psycopg import sql

from sortyard.kernel.admission import Admission, Different, Refused, admit
from sortyard.kernel.capabilities import CapabilityError, Lane, example_text, load
from sortyard.kernel.ledger import queue
from sortyard.kernel.scheduler import FIRST_RECORD_WINDOW, Scheduler, grant
from sortyard.lane.jobs import ITEM_LABEL
from sortyard.lane.worker import item_label
from tests.api_harness import OTHER_WS, WS
from tests.kernel_db import PROJECTS, SPEC, Connect, admitted, database, enter, record, transition
from tests.pg import requires_postgres
from tests.runtime_harness import CHECK, VERIFY_TABLE, Service, World, drive, world
from tests.worker_harness import LANE

TWO = replace(LANE, slots=2)
OTHER = replace(LANE, name="other", slots=1)
LANES = {TWO.name: TWO, OTHER.name: OTHER}


@pytest.fixture
def connect() -> Iterator[Connect]:
    yield from database()


def queued(
    connect: Connect, *items: str, lane: str = TWO.name, tenant: str = WS, **more: Any
) -> None:
    for item in items:
        admitted(connect, LANES, item, lane=lane, tenant=tenant, **more)
        enter(connect, item, "admitted", tenant=tenant)


def ask(scheduler: Scheduler, item: str, tenant: str = WS) -> bool:
    """Whether the scheduler dispatches the item when asked now."""
    reply = scheduler({"tenant": tenant, "item": item, "state": "admitted", "dispatch": 1})
    assert reply is None or reply["outcome"] == "dispatched"
    return reply is not None


def granted(connect: Connect) -> list[str]:
    with connect() as conn:
        rows = conn.execute("SELECT item_id FROM sortyard.item_slot ORDER BY item_id").fetchall()
    return [row[0] for row in rows]


@requires_postgres
def test_items_dispatch_in_link_order_within_the_lane_slot_count(connect: Connect) -> None:
    """Items dispatch in link order within the lane slot count (between items that hold back
    as many others: which holds more goes first, tests/test_held_first.py)."""
    scheduler = Scheduler(connect, LANES)
    queued(connect, "A")
    queued(connect, "B", blocked_by=("A",))
    queued(connect, "C", "D")
    queued(connect, "E", blocked_by=("B",))
    # Asked last to first. Two slots: A, and C, the next one that nothing holds back. B
    # waits on A although it was created before C; D and E wait for a slot. C asks before A,
    # which holds B and E: C is not dispatched before it, though both fit, and nothing is
    # granted ahead of an ask. A is dispatched when it asks; then C, asked again.
    assert [ask(scheduler, item) for item in "EDC"] == [False, False, False]
    assert granted(connect) == []
    assert [ask(scheduler, item) for item in "BAC"] == [False, True, True]
    assert granted(connect) == ["A", "C"]
    # Asked again, the answer is the same and nothing more is granted.
    assert [ask(scheduler, item) for item in "ABCDE"] == [True, False, True, False, False]
    assert granted(connect) == ["A", "C"]
    for item in "AC":
        enter(connect, item, "preflight")
    # A is in work, not merged: B stays blocked, and both slots are held.
    enter(connect, "A", "building")
    assert not any(ask(scheduler, item) for item in "BDE")
    # A merges. One slot is free, and it goes to B: created before D, and no longer blocked.
    enter(connect, "A", "merged")
    assert [ask(scheduler, item) for item in "EDB"] == [False, False, True]
    enter(connect, "B", "preflight")
    # C merges: D. E is blocked by B until it is merged, whatever is free.
    enter(connect, "C", "merged")
    assert [ask(scheduler, item) for item in "ED"] == [False, True]
    enter(connect, "D", "preflight")
    enter(connect, "D", "merged")
    assert not ask(scheduler, "E")
    enter(connect, "B", "merged")
    assert ask(scheduler, "E")
    assert granted(connect) == list("ABCDE")


@requires_postgres
def test_ten_items_asked_for_at_once_take_two_slots_and_no_more(connect: Connect) -> None:
    """Ten items admitted at once on a lane with two slots: however many workers ask at the
    same moment, the two created first are dispatched (one at a time) and no third."""
    items = [f"ITEM-{number:02d}" for number in range(1, 11)]
    queued(connect, *items)

    def asked_by_a_worker(item: str) -> bool:
        return ask(Scheduler(connect, LANES), item)  # its own scheduler: nothing is shared

    with ThreadPoolExecutor(20) as pool:
        answers = list(pool.map(asked_by_a_worker, [*reversed(items), *items]))
    # Only the first ready one is dispatched at a time: ITEM-02 is when it asks after ITEM-01
    # was, which in one pass of concurrent asks it may not; the next pass settles it.
    assert granted(connect) in (items[:1], items[:2])
    assert sum(answers) >= 1
    with ThreadPoolExecutor(20) as pool:
        list(pool.map(asked_by_a_worker, [*reversed(items), *items]))
    assert granted(connect) == items[:2]
    # A freed slot goes to the next one created, and to no other, however many ask at once.
    # (Draining the rest one merge at a time is the link-order test's, and the bound's.)
    enter(connect, items[0], "preflight")
    enter(connect, items[0], "merged")
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(asked_by_a_worker, reversed(items)))
    assert granted(connect) == items[:3]


@requires_postgres
def test_more_waiters_than_slots_never_puts_more_than_the_slot_count_out_of_the_queue(
    connect: Connect,
) -> None:
    """A slot is held from dispatch until the item is merged, a wait on a need and a decision
    included: with more waiters than slots, exactly `slots` items are out of the queue, before
    the need closes and after."""
    scheduler = Scheduler(connect, LANES)
    items = [f"ITEM-{number}" for number in range(1, 6)]
    queued(connect, *items)

    def out_of_the_queue() -> list[str]:
        with connect() as conn:
            rows = conn.execute(
                "SELECT id FROM sortyard.item WHERE state_kind NOT IN ('queue', 'terminal')"
                " ORDER BY position"
            ).fetchall()
        return [row[0] for row in rows]

    def offer_everyone() -> list[str]:
        """Every queued item is asked, as a pass of the observer does; whoever is dispatched
        goes to preflight and fails the lane-wide need: it waits."""
        moved = []
        for item in reversed(items):
            if item not in out_of_the_queue() and item not in merged and ask(scheduler, item):
                enter(connect, item, "preflight")
                enter(connect, item, "waiting", detail={"need": "secret:X"})
                moved.append(item)
        return moved

    merged: list[str] = []
    # A need the whole lane fails: the first two wait on it, and however often the rest are
    # offered, they stay in the queue. Five items do not drain into the gap. Offered last to
    # first, ITEM-2 is not dispatched before ITEM-1 (held-first): it goes on the next pass.
    assert offer_everyone() == items[:1]
    assert offer_everyone() == items[1:2]
    for _ in range(3):
        assert offer_everyone() == []
    assert out_of_the_queue() == items[:2] and granted(connect) == items[:2]
    # The gap closes: the two return to preflight. Still two out of the queue, never more.
    for item in items[:2]:
        enter(connect, item, "preflight")
    assert offer_everyone() == [] and out_of_the_queue() == items[:2]
    # A decision holds the slot too.
    enter(connect, items[0], "decision")
    assert offer_everyone() == [] and out_of_the_queue() == items[:2]
    # Each merge frees one slot, for the next item created, and the bound holds throughout.
    for done, following in zip(items, items[2:], strict=False):
        enter(connect, done, "merged")
        merged.append(done)
        assert offer_everyone() == [following]
        assert len(out_of_the_queue()) == 2
        assert offer_everyone() == []


@requires_postgres
def test_a_withdrawn_item_releases_its_slot_and_the_next_queued_item_is_dispatched(
    connect: Connect,
) -> None:
    """A withdrawn item releases its slot and the next queued item is dispatched. What it
    blocks stays queued, and the queue says it is blocked by a withdrawn item."""
    scheduler = Scheduler(connect, LANES)
    queued(connect, "A", "B", "C")
    queued(connect, "D", blocked_by=("A",))
    queued(connect, "E", blocked_by=("B",))
    queued(connect, "F")
    assert [ask(scheduler, item) for item in "ABCDEF"] == [True, True, False, False, False, False]
    for item in "AB":
        enter(connect, item, "preflight")
        enter(connect, item, "building")
    assert not any(ask(scheduler, item) for item in "CDEF")  # both slots are held
    # A is withdrawn mid-build (through the decision, as its workflow goes). Its slot is free
    # at once and goes to C, the next one created; then no further: one slot, one item.
    enter(connect, "A", "decision")
    assert not any(ask(scheduler, item) for item in "CDEF")  # a decision holds the slot
    enter(connect, "A", "withdrawn")
    assert [ask(scheduler, item) for item in "FEDC"] == [False, False, False, True]
    enter(connect, "C", "preflight")
    assert not any(ask(scheduler, item) for item in "DEF")
    # B merges. E, blocked by the merged B, is dispatched. D is blocked by the withdrawn A
    # and is not, although it is older than F and a slot is free: only a merge clears a link.
    enter(connect, "B", "merged")
    assert [ask(scheduler, item) for item in "DE"] == [False, True]
    enter(connect, "E", "preflight")
    enter(connect, "C", "merged")
    assert [ask(scheduler, item) for item in "DF"] == [False, True]
    enter(connect, "F", "preflight")
    enter(connect, "E", "merged")
    enter(connect, "F", "merged")
    assert not ask(scheduler, "D")  # every slot free, and D still waits
    assert granted(connect) == list("ABCEF")
    # The queue shows D, alone, still queued, and names what holds it: A, withdrawn. A itself
    # is not in the queue.
    with connect() as conn:
        (row,) = queue(conn, WS, "proj-a")
    assert (row["id"], row["state"], row["blocked_by"]) == ("D", "admitted", ["A"])
    assert row["ended_blockers"] == {"A": "withdrawn"}
    # An item withdrawn from the queue itself held no slot, takes none, and is never offered
    # one.
    queued(connect, "G", lane=OTHER.name)
    queued(connect, "H", lane=OTHER.name)
    enter(connect, "G", "decision")
    enter(connect, "G", "withdrawn")
    assert [ask(scheduler, item) for item in "GH"] == [False, True]
    assert granted(connect) == list("ABCEFH")


@requires_postgres
def test_slots_are_counted_per_lane_and_an_item_without_a_spec_is_not_dispatched(
    connect: Connect,
) -> None:
    scheduler = Scheduler(connect, LANES)
    queued(connect, "A", "B", "C")
    queued(connect, "X", "Y", lane=OTHER.name)
    queued(connect, "THEIRS", tenant=OTHER_WS)
    # The other lane has one slot of its own; another tenant's item on the same lane queues
    # behind the lane's two, since a lane's slots are its workers, whoever's items they run.
    assert [ask(scheduler, item) for item in "ABCXY"] == [True, True, False, True, False]
    assert not ask(scheduler, "THEIRS", OTHER_WS)
    # An item of a lane this service does not run, and an id that was never admitted.
    assert not ask(Scheduler(connect, {TWO.name: TWO}), "Y")
    assert not ask(scheduler, "NEVER-ADMITTED")
    # A blocker is merged only in the state the table marks merged.
    queued(connect, "LATER", lane=OTHER.name, blocked_by=("X",))
    enter(connect, "X", "preflight")
    enter(connect, "X", "waiting")
    assert not ask(scheduler, "Y") and not ask(scheduler, "LATER")
    enter(connect, "X", "merged")
    assert ask(scheduler, "Y") and not ask(scheduler, "LATER")  # one slot: Y was first


def test_a_lane_declares_its_slots_and_the_checks_of_a_repository() -> None:
    """`slots` is a whole number above zero, one when left out; `checks` is a list of names,
    and an empty list is not the same as none given."""
    text = example_text()
    example = load(text)
    assert example.slots == 2 and example.repositories["example/app"].checks == ("test",)
    assert example.repositories["example/charts"].checks is None
    assert load(text.replace("slots = 2\n", "")).slots == 1
    assert (
        load(text.replace('checks = ["test"]', "checks = []")).repositories["example/app"].checks
        == ()
    )
    for broken in ("slots = 0", "slots = -1", 'slots = "2"', "slots = 1.5", "slots = true"):
        with pytest.raises(CapabilityError) as refused:
            load(text.replace("slots = 2", broken))
        assert refused.value.rule == "malformed-file"
    for broken in ('checks = "test"', "checks = [1]", 'checks = [""]'):
        with pytest.raises(CapabilityError):
            load(text.replace('checks = ["test"]', broken))
    assert isinstance(example, Lane)


ROUNDS, AT_ONCE = 3, 5


@requires_postgres
def test_items_admitted_at_the_same_moment_are_dispatched_in_the_order_they_were_admitted(
    connect: Connect,
) -> None:
    """Items admitted at the same moment are dispatched in the order they were admitted.

    Round after round, AT_ONCE items are admitted to a one-slot lane at once, each in its own
    transaction as concurrent API workers admit them. Each item's workflow then records its
    admitted transition and asks the scheduler on its own thread, as the engine runs
    independent workflows: the item admitted last first (the order that dispatched it ahead
    of the rest before SORTYARD-190), then the rest at once. The order admission wrote the
    items (`position`) is the order they are dispatched, whichever workflow records first; the
    one exception is an item whose blocker is not merged, which later items pass.
    """
    rounds = {f"round-{n}": replace(LANE, name=f"round-{n}", slots=1) for n in range(ROUNDS)}
    lanes = {**LANES, **rounds}
    pool = ThreadPoolExecutor(AT_ONCE * 2)

    def together(work: Any, items: list[str]) -> list[Any]:
        start = threading.Barrier(len(items))

        def one(item: str) -> Any:
            start.wait()
            return work(item)

        return list(pool.map(one, items))

    def recorded_and_asked(item: str) -> bool:
        enter(connect, item, "admitted")  # the workflow's first step: record, then ask
        return ask(Scheduler(connect, lanes), item)

    try:
        for lane in rounds:
            blocker = f"{lane}-blocker"
            queued(connect, blocker, lane=OTHER.name)
            items = [f"{lane}-{n}" for n in range(AT_ONCE)]
            blocked = items[1]
            together(
                lambda item, lane=lane, blocker=blocker, blocked=blocked: admitted(
                    connect,
                    lanes,
                    item,
                    lane=lane,
                    blocked_by=(blocker,) if item == blocked else (),
                ),
                items,
            )
            with connect() as conn:
                rows = conn.execute(
                    "SELECT id FROM sortyard.item WHERE id = ANY(%s) ORDER BY position", (items,)
                ).fetchall()
            admission_order = [row[0] for row in rows]
            # The engine runs the workflows in an order of its own. The worst one: the item
            # admitted last records and asks first; then the rest, at once, in any order.
            latest = [item for item in admission_order if item != blocked][-1]
            recorded_and_asked(latest)
            rest = [item for item in items if item != latest]
            random.shuffle(rest)
            together(recorded_and_asked, rest)
            dispatched: list[str] = []
            while len(dispatched) < AT_ONCE:
                with connect() as conn:
                    (held,) = conn.execute(
                        "SELECT item_id FROM sortyard.item_slot WHERE lane = %s AND NOT"
                        " item_id = ANY(%s)",
                        (lane, dispatched),
                    ).fetchall()
                dispatched.append(held[0])
                enter(connect, held[0], "preflight")
                enter(connect, held[0], "merged")
                if len(dispatched) == AT_ONCE - 1:
                    enter(connect, blocker, "preflight")
                    enter(connect, blocker, "merged")
                # An observer pass: every item still queued is asked again, at once.
                waiting = [item for item in items if item not in dispatched]
                if waiting:
                    together(lambda item: ask(Scheduler(connect, lanes), item), waiting)
            # The blocked item is passed by every later one, and goes once its blocker merges.
            expected = [item for item in admission_order if item != blocked] + [blocked]
            assert dispatched == expected, f"{lane}: admitted {admission_order}"
    finally:
        pool.shutdown()


@requires_postgres
def test_an_admitted_item_that_never_records_holds_its_place_only_for_the_window(
    connect: Connect,
) -> None:
    """An admitted item whose workflow has not recorded `admitted` keeps its place ahead of a
    later item for FIRST_RECORD_WINDOW; past it the item counts as stuck and the later one goes."""
    scheduler = Scheduler(connect, LANES)
    admitted(connect, LANES, "SILENT", lane=OTHER.name)  # no workflow records it
    queued(connect, "LATER", lane=OTHER.name)
    assert not ask(scheduler, "LATER")
    with connect() as conn:
        conn.execute(
            "UPDATE sortyard.item SET created_at = now() - %s - interval '1 second'"
            " WHERE workspace_id = %s AND id = 'SILENT'",
            (FIRST_RECORD_WINDOW, WS),
        )
    assert ask(scheduler, "LATER")
    assert granted(connect) == ["LATER"]


def links(connect: Connect) -> list[tuple[str, str]]:
    with connect() as conn:
        rows = conn.execute("SELECT item_id, blocked_by FROM sortyard.item_link ORDER BY 1, 2")
        return [(row[0], row[1]) for row in rows.fetchall()]


@requires_postgres
def test_items_blocked_by_a_withdrawn_item_follow_the_item_that_replaces_it(
    connect: Connect,
) -> None:
    """must_catch (SY-V3-ESCALATION-FREES-SLOT): items blocked by an escalated item left queued
    for ever after the default. The escalated item is withdrawn by the default; its filer admits
    the work again with `replaces`, and what the withdrawn item blocked waits on the new one, is
    dispatched once it merges, and is never left waiting on the withdrawn id."""
    scheduler = Scheduler(connect, LANES)
    queued(connect, "A")
    queued(connect, "D", blocked_by=("A",))
    queued(connect, "E", blocked_by=("D",))
    assert [ask(scheduler, item) for item in "ADE"] == [True, False, False]
    for state in ("preflight", "building", "decision", "escalated", "decision", "withdrawn"):
        enter(connect, "A", state)
    assert not ask(scheduler, "D")  # a withdrawn blocker still blocks
    queued(connect, "A2", replaces="A")
    assert links(connect) == [("D", "A2"), ("E", "D")]
    with connect() as conn:
        rows = {row["id"]: row for row in queue(conn, WS, "proj-a")}
    assert (rows["D"]["blocked_by"], rows["D"]["ended_blockers"]) == (["A2"], {})
    assert [ask(scheduler, item) for item in ("D", "A2")] == [False, True]
    enter(connect, "A2", "preflight")
    enter(connect, "A2", "merged")
    assert ask(scheduler, "D")


@requires_postgres
def test_replaces_names_an_ended_unmerged_item_and_never_makes_an_item_wait_on_itself(
    connect: Connect,
) -> None:
    queued(connect, "LIVE")
    queued(connect, "W")
    queued(connect, "X", blocked_by=("W",))
    queued(connect, "M")
    for item, end in (("W", "withdrawn"), ("M", "merged")):
        enter(connect, item, "preflight")
        enter(connect, item, end)
    before = links(connect)

    def refused(item: str, replaces: str, blocked_by: tuple[str, ...] = ()) -> list[str]:
        asked = Admission(
            tenant=WS,
            item=item,
            project=PROJECTS[WS],
            title=item,
            lane=TWO.name,
            repository=next(iter(TWO.repositories)),
            spec=SPEC,
            blocked_by=blocked_by,
            replaces=replaces,
        )
        with connect() as conn, pytest.raises(Refused) as error:
            admit(conn, LANES, asked)
        return error.value.reasons

    # Not ended, merged, unknown: nothing to replace.
    for replaced in ("LIVE", "M", "NOPE"):
        assert [r.split(":")[0] for r in refused("N", replaced)] == ["bad-replaces"], replaced
    # N blocked by X, which waits on W: moving X's link to N would make N wait on itself.
    assert [r.split(":")[0] for r in refused("N", "W", ("X",))] == ["bad-replaces"]
    assert [r.split(":")[0] for r in refused("N", "W", ("W",))] == ["bad-replaces"]
    assert links(connect) == before  # a refused item changes no link


def withdrawn(connect: Connect, *items: str) -> None:
    for item in items:
        for state in ("preflight", "decision", "withdrawn"):
            enter(connect, item, state)


def asking(item: str, replaces: str | None = None, blocked_by: tuple[str, ...] = ()) -> Admission:
    return Admission(
        tenant=WS,
        item=item,
        project=PROJECTS[WS],
        title=f"Item {item}",
        lane=TWO.name,
        repository=next(iter(TWO.repositories)),
        spec=SPEC,
        blocked_by=blocked_by,
        replaces=replaces,
    )


def waits_on_lock(connect: Connect, pid: int) -> bool:
    """Whether a session is waiting on a lock the session `pid` holds."""
    with connect() as conn:
        row = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", [pid]
        ).fetchone()
    return row is not None and row[0] > 0


@requires_postgres
def test_two_replacements_admitted_at_the_same_moment_cannot_close_a_cycle(
    connect: Connect,
) -> None:
    """X waits on the withdrawn A and Y on the withdrawn B. A2 replaces A and is blocked by Y,
    while B2 replaces B and is blocked by X: each check alone passes, and both together would
    make A2 -> Y -> B2 -> X -> A2. The second waits for the first to commit, then sees its
    links and is refused."""
    queued(connect, "A", "B")
    queued(connect, "X", blocked_by=("A",))
    queued(connect, "Y", blocked_by=("B",))
    withdrawn(connect, "A", "B")
    first = connect()
    try:
        assert admit(first, LANES, asking("A2", "A", ("Y",)))  # not committed yet
        outcome: list[Any] = []

        def second() -> None:
            try:
                with connect() as conn:
                    outcome.append(admit(conn, LANES, asking("B2", "B", ("X",))))
            except Refused as refused:
                outcome.append(refused.reasons)

        racing = threading.Thread(target=second)
        racing.start()
        # It waits on the first's lock: Postgres shows its session blocked by the first's.
        deadline = time.monotonic() + 30
        while not waits_on_lock(connect, first.info.backend_pid):
            assert time.monotonic() < deadline, "the second admission never waited on the lock"
            assert racing.is_alive() and outcome == [], outcome
            time.sleep(0.02)
        assert racing.is_alive() and outcome == []
        first.commit()
    finally:
        first.close()
    racing.join(timeout=30)
    ((reason,),) = outcome
    assert reason.startswith("bad-replaces:")
    assert links(connect) == [("A2", "Y"), ("X", "A2"), ("Y", "B")]


@requires_postgres
def test_admitting_the_same_item_again_is_compared_with_what_it_was_admitted_with(
    connect: Connect,
) -> None:
    """The retry contract holds across a replacement. D, admitted blocked by A, has its link
    moved to A2: admitting D again exactly as asked answers that it is there (false), not that
    it differs. A2 admitted again with the same `replaces` answers the same; with another one
    it is a different item, refused, never quietly accepted."""
    queued(connect, "A", "B")
    queued(connect, "D", blocked_by=("A",))
    withdrawn(connect, "A", "B")
    with connect() as conn:
        assert admit(conn, LANES, asking("A2", "A"))
    assert links(connect) == [("D", "A2")]
    with connect() as conn:
        assert not admit(conn, LANES, asking("D", blocked_by=("A",)))
        assert not admit(conn, LANES, asking("A2", "A"))
        with pytest.raises(Different):
            admit(conn, LANES, asking("A2", "B"))
        with pytest.raises(Different):
            admit(conn, LANES, asking("A2"))
    assert links(connect) == [("D", "A2")]


# sy-escalated-slot-grace CASES 1-4: a table whose escalated state says
# slot = { release-after = "30m" } keeps the escalated item's grant through a short wait on a
# person, and gives it back when the window ends. Run end to end: the kernel service as its
# console script runs it, items admitted and answered over the API (tests/runtime_harness.py).
_RELEASE = '[states.escalated]\nowner = "person"\nslot = "release"\n'
assert VERIFY_TABLE.count(_RELEASE) == 1
GRACE_TABLE = VERIFY_TABLE.replace(
    _RELEASE, '[states.escalated]\nowner = "person"\nslot = { release-after = "30m" }\n'
)


def _grants(w: World) -> dict[str, Any]:
    """The lane's grants: item -> when it was granted."""
    with w.connect() as conn:
        rows = conn.execute(
            "SELECT item_id, granted_at FROM sortyard.item_slot WHERE workspace_id = %s", [WS]
        ).fetchall()
    return dict(rows)


def _answer(w: World, item: str, answer: str) -> int:
    body = {"answer": answer, "reason": "a person answers"}
    return w.api.ws("POST", f"/items/{item}/requests", "operator", body).status


def _launched(w: World, item: str) -> int:
    """How many Jobs the cluster accepted for the item."""
    label = item_label(WS, item)
    return sum(
        1
        for exchange in w.cluster.exchanges
        if exchange.method == "POST"
        and exchange.path.endswith("/jobs")
        and exchange.status == 201
        and exchange.response["metadata"]["labels"][ITEM_LABEL] == label
    )


def _free(w: World) -> int:
    """The lane's free slot count, as the pickup preview shows it."""
    reply = w.api.ws("GET", "/pickup-preview?project_id=proj-a", "viewer")
    assert reply.status == 200, reply.body
    (lane,) = [lane for lane in reply.body["lanes"] if lane["lane"] == "walwarden"]
    return int(lane["free"])


async def _escalate_beside_a_queued_item(w: World, service: Service) -> None:
    """E escalates on a lane of two slots, H holding the other one and X queued behind them."""
    w.red_always, w.held = {"E"}, {"H", "X"}
    for item in ("E", "H"):
        assert w.admit(item).status == 201
    await drive(w, service, lambda: set(_grants(w)) == {"E", "H"}, "E and H slotted")
    assert w.admit("X").status == 201
    await drive(w, service, lambda: w.states()["E"] == "escalated", "E escalated")
    for _ in range(3):
        await service.run_pass()
        await w.turn()


def _after_escalated(w: World, item: str) -> list[str]:
    path = [
        e["transition"]["to"]
        for e in w.timeline(item)
        if e["transition"]["name"] not in ("escalation", "admit")
    ]
    return path[path.index("escalated") + 1 :]


# The window on a controlled clock (sy-flaky-slot-grace-window-test). Every window the kernel
# reads is against the database's clock_timestamp() (sortyard.kernel.scheduler CUTOFF, the
# record step's grant writes in sortyard.lane.runtime). The test database's search_path puts a
# schema of the test's ahead of pg_catalog, holding a clock_timestamp() that reads one stored
# time: it stands still, and moves only when the test sets it, so the window ends when the test
# moves the clock past it, never because the machine was slow. The service connects after the
# clock is in place (a `Service` opens its own connections).
_CLOCK = "sy_test_clock"


def _set_clock(w: World, at: datetime | None) -> None:
    """Set the controlled clock to `at` (None: leave it where it is), and check that a new
    connection reads exactly that time, twice, with no drift between."""
    with w.connect() as conn:
        row = conn.execute(
            f"UPDATE {_CLOCK}.now_is SET at = COALESCE(%s, at) RETURNING at", [at]
        ).fetchone()
    assert row is not None and (at is None or row[0] == at), (at, row)
    with w.connect() as conn:  # a new connection reads the stored time, and it stands still
        first = conn.execute("SELECT clock_timestamp()").fetchone()
        second = conn.execute("SELECT clock_timestamp()").fetchone()
    assert first == second == row, (row, first, second)


def _controlled_clock(w: World) -> None:
    with w.connect() as conn:
        conn.execute(f"CREATE SCHEMA {_CLOCK}")
        conn.execute(f"CREATE TABLE {_CLOCK}.now_is (at timestamptz NOT NULL)")
        conn.execute(f"INSERT INTO {_CLOCK}.now_is VALUES (pg_catalog.clock_timestamp())")
        conn.execute(
            f"CREATE FUNCTION {_CLOCK}.clock_timestamp() RETURNS timestamptz LANGUAGE sql"
            f" VOLATILE AS $$ SELECT at FROM {_CLOCK}.now_is $$"
        )
        conn.execute(
            sql.SQL('ALTER DATABASE {} SET search_path = {}, pg_catalog, "$user", public').format(
                sql.Identifier(conn.info.dbname), sql.Identifier(_CLOCK)
            )
        )
    _set_clock(w, None)


def _window_end(w: World, item: str, window: float) -> datetime:
    """When the item's window ends: its entry into the stay plus `window`, which is the time
    the kernel wrote on its grant."""
    with w.connect() as conn:
        row = conn.execute(
            "SELECT i.entered_at + make_interval(secs => %s), g.release_at"
            " FROM sortyard.item AS i JOIN sortyard.item_slot AS g"
            "   ON (g.workspace_id, g.item_id) = (i.workspace_id, i.id)"
            " WHERE i.workspace_id = %s AND i.id = %s",
            [window, WS, item],
        ).fetchone()
    assert row is not None and row[0] == row[1], f"{item}'s grant has no window of {window}s: {row}"
    end: datetime = row[0]
    return end


def _machine_time(w: World) -> datetime:
    """The machine's time, as the database reads it under the controlled clock."""
    with w.connect() as conn:
        row = conn.execute("SELECT pg_catalog.clock_timestamp()").fetchone()
    assert row is not None
    now: datetime = row[0]
    return now


def _clock_at(w: World, item: str, window: float, by: float) -> None:
    """Set the controlled clock `by` seconds after the item's window ends (before it, if
    negative)."""
    _set_clock(w, _window_end(w, item, window) + timedelta(seconds=by))


async def _until_moved(w: World, service: Service, item: str, count: int, what: str) -> None:
    """Observer passes until the item's ledger has `count` entries after escalated: waits on
    the kernel's own record of the item, not on how long that takes."""
    await drive(w, service, lambda: len(_after_escalated(w, item)) >= count, what)


GRACE_SECONDS = 30 * 60.0


@requires_postgres
def test_an_item_answered_within_its_window_keeps_its_grant_and_goes_straight_back_to_work(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1: under a table whose escalated state says slot = { release-after = "30m" }, an
    item entering escalated keeps its grant, and the lane's free slot count does not grow (X,
    queued, is not dispatched). CASE 2: answered within the window, it goes on to the answer's
    state through admitted with no wait there and no second grant written. The window is on a
    controlled clock, set to the window's last second when E is answered, so no real-time wait
    decides the outcome. Answered in time, no window is left on the grant: with the clock moved
    past that window while E is still checking, E keeps the slot and X stays queued (the pickup
    preview and the timelines show it), and when E escalates again on the same grant, its
    window is that stay's own, not the one it was answered in."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=GRACE_TABLE) as w:
            _controlled_clock(w)
            service = Service(w)
            try:
                await _escalate_beside_a_queued_item(w, service)
                grants = _grants(w)
                assert set(grants) == {"E", "H"}  # CASE 1: E keeps its grant
                assert w.states()["X"] == "admitted" and _free(w) == 0
                end = _window_end(w, "E", GRACE_SECONDS)
                _set_clock(w, end - timedelta(seconds=1))  # the last second of E's window
                assert _free(w) == 0
                # E's check is run again and has not reported: answered, E stays checking.
                (head,) = [p.head for p in w.repo.pulls if p.branch == w.branch("E")]
                w.ci_held = True
                w.fake.check(w.repo, head, CHECK, None)
                assert _answer(w, "E", "recheck") == 202
                await _until_moved(w, service, "E", 3, "E through decision and admitted")
                assert _after_escalated(w, "E") == ["decision", "admitted", "checking"]
                assert _grants(w)["E"] == grants["E"]  # the same grant, not a second one
                assert w.states()["X"] == "admitted" and "X" not in _grants(w)
                # Past the window E was answered in, E still checking: no deadline is left on
                # its grant, so the slot stays E's and X stays queued, as the pickup preview
                # and both items' timelines show.
                _set_clock(w, end + timedelta(seconds=GRACE_SECONDS))
                for _ in range(5):
                    await service.run_pass()
                    await w.turn()
                assert _free(w) == 0
                assert _after_escalated(w, "E") == ["decision", "admitted", "checking"]
                assert w.path("X")[-1] == "admitted"
                assert _grants(w)["E"] == grants["E"] and "X" not in _grants(w)
                # The stay E escalates into next is entered at the engine's time (the machine's
                # clock), and its window is written from it: the controlled clock goes back to
                # that time so the new window is read against the clock it was written on.
                _set_clock(w, _machine_time(w))
                w.ci_held = False
                w.fake.check(w.repo, head, CHECK, "failure")  # E's check reports red again
                # Answered in time, the grant is E's as any grant: no window is left armed on
                # it. E, red again, escalates again on the same grant, and its window is that
                # stay's own (its entry plus the window), not the one it was answered in.
                await _until_moved(w, service, "E", 5, "E red again and escalated again")
                assert _after_escalated(w, "E")[3:5] == ["decision", "escalated"]
                assert _grants(w)["E"] == grants["E"]
                assert _window_end(w, "E", GRACE_SECONDS) > end
                assert w.states()["X"] == "admitted" and "X" not in _grants(w)
            finally:
                await service.kill()
            assert _after_escalated(w, "E")[:3] == ["decision", "admitted", "checking"]

    asyncio.run(scenario())


@requires_postgres
def test_an_item_answered_after_its_window_loses_its_grant_to_the_queue(
    tmp_path: pathlib.Path,
) -> None:
    """Under the same 30-minute window and the controlled clock: moved past E's window and E
    answered before any sweep has run (its ended grant still in the table), the answer does
    not revive the grant: X, queued ahead of E (Y waits on it), takes the slot and is
    dispatched, and E goes through admitted and waits there for a slot, with no grant and
    nothing launched."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=GRACE_TABLE) as w:
            _controlled_clock(w)
            service = Service(w)
            try:
                await _escalate_beside_a_queued_item(w, service)
                assert set(_grants(w)) == {"E", "H"} and w.states()["X"] == "admitted"
                # Y, blocked by X, puts X first in the queue (held-first), ahead of E, admitted
                # before it: the slot E gives back is X's to take, whichever asks first.
                assert w.admit("Y", blocked_by=["X"]).status == 201
                # Past E's window with the observer paused: E's grant, ended, is still there
                # (no sweep has run) when the answer comes. The answer must not revive it.
                _clock_at(w, "E", GRACE_SECONDS, 1)
                assert set(_grants(w)) == {"E", "H"} and w.states()["E"] == "escalated"
                jobs = _launched(w, "E")
                assert _answer(w, "E", "recheck") == 202
                await drive(
                    w,
                    service,
                    lambda: (
                        set(_grants(w)) == {"H", "X"}
                        and w.states()["X"] != "admitted"
                        and len(_after_escalated(w, "E")) >= 2
                    ),
                    "X takes E's slot and is dispatched, E answered back in the queue",
                )
                for _ in range(5):
                    await service.run_pass()
                    await w.turn()
                assert w.states()["E"] == "admitted" and "E" not in _grants(w)
                assert _launched(w, "E") == jobs  # it waits for a slot, with nothing launched
            finally:
                await service.kill()
            assert _after_escalated(w, "E") == ["decision", "admitted"]

    asyncio.run(scenario())


# CASE 4 on the clock: a window of two minutes, waited out in real time, so nothing in the
# database is edited and a window shorter or longer than the table's would fail it.
GRACE_2M = VERIFY_TABLE.replace(
    _RELEASE, '[states.escalated]\nowner = "person"\nslot = { release-after = "2m" }\n'
)
WINDOW = 120.0


def _clock(w: World, item: str) -> float:
    """Seconds since the item entered its state, by the database's clock."""
    with w.connect() as conn:
        row = conn.execute(
            "SELECT extract(epoch FROM clock_timestamp() - entered_at) FROM sortyard.item"
            " WHERE workspace_id = %s AND id = %s",
            [WS, item],
        ).fetchone()
    assert row is not None
    return float(row[0])


def _grant_rows(w: World) -> list[tuple[Any, ...]]:
    with w.connect() as conn:
        return conn.execute(
            "SELECT * FROM sortyard.item_slot WHERE workspace_id = %s ORDER BY item_id", [WS]
        ).fetchall()


async def _until(w: World, service: Service, item: str, seconds: float) -> None:
    """Observer passes until the item has been in its state `seconds` by the database clock."""
    while (left := seconds - _clock(w, item)) > 0:
        await asyncio.sleep(min(left, 5.0))
        await service.run_pass()
        await w.turn()


@requires_postgres
def test_an_unanswered_window_survives_a_restart_then_releases_the_grant_to_the_queue(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 4: the window survives a kernel restart: E, escalated before it under a table whose
    window is two minutes, holds its slot after it until the window ends (the pickup preview
    shows no free slot and X stays queued, just before the boundary), and gives it back then,
    with nothing in the database edited. CASE 3: then X, queued, is dispatched, and E's answer
    after the window goes through admitted and waits for a slot."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=GRACE_2M) as w:
            first = Service(w)
            try:
                await _escalate_beside_a_queued_item(w, first)
            finally:
                await first.kill()
            assert set(_grants(w)) == {"E", "H"}
            kept = _grant_rows(w)
            assert _clock(w, "E") < WINDOW - 20, "the escalation took most of the window"
            second = Service(w)  # the kernel restarts within the window
            try:
                # Not earlier: just before the window ends, E still holds its slot.
                await _until(w, second, "E", WINDOW - 10)
                for _ in range(3):
                    await second.run_pass()
                    await w.turn()
                assert set(_grants(w)) == {"E", "H"} and w.states()["X"] == "admitted"
                assert w.states()["E"] == "escalated" and _free(w) == 0
                assert _grant_rows(w) == kept  # the grant as it was written, untouched
                assert _clock(w, "E") < WINDOW, "the check ran after the window ended"
                # Not never: once the window has ended, E's grant is given back and X, next in
                # the queue, dispatched.
                await _until(w, second, "E", WINDOW)
                await drive(
                    w,
                    second,
                    lambda: set(_grants(w)) == {"H", "X"} and w.states()["X"] != "admitted",
                    "X takes E's slot and is dispatched",
                )
                assert w.states()["E"] == "escalated"
                jobs = _launched(w, "E")
                assert _answer(w, "E", "recheck") == 202  # answered after the window
                await drive(w, second, lambda: w.states()["E"] == "admitted", "E queued again")
                for _ in range(5):
                    await second.run_pass()
                    await w.turn()
                assert w.states()["E"] == "admitted" and "E" not in _grants(w)
                assert _launched(w, "E") == jobs  # it waits for a slot, with nothing launched
            finally:
                await second.kill()

    asyncio.run(scenario())


# The record step's grant writes, at the database (sy-escalated-slot-grace): each in the
# transaction that records the stay, and only by the call that records it.
def _window(connect: Connect, item: str) -> tuple[Any, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT release_at, release_paused FROM sortyard.item_slot"
            " WHERE workspace_id = %s AND item_id = %s",
            [WS, item],
        ).fetchone()
    return None if row is None else (row[0], row[1])


def _slotted(connect: Connect, item: str) -> None:
    queued(connect, item)
    with connect() as conn:
        grant(conn, WS, item, TWO.name)


@requires_postgres
def test_a_decision_that_sends_the_item_back_to_its_stay_keeps_the_stay_s_window(
    connect: Connect,
) -> None:
    """A decision on the escalation that resumes it (a request that falls back to resume) hands
    the stay its own window back, never none: the grant is still given back when it ends."""
    _slotted(connect, "E")
    enter(connect, "E", "escalated", releases=True, release_after=1.0)
    deadline = _window(connect, "E")
    assert deadline is not None and deadline[0] is not None
    enter(connect, "E", "decision", releases=False)
    assert _window(connect, "E") == (None, deadline[0])  # held aside while it is decided
    enter(connect, "E", "escalated", releases=True, release_after=1.0, resumed=True)
    assert _window(connect, "E") == (deadline[0], None)
    time.sleep(1.2)
    Scheduler(connect, LANES).sweep()
    assert granted(connect) == []


@requires_postgres
def test_a_late_retry_of_the_escalation_never_rearms_the_window_of_an_item_back_at_work(
    connect: Connect,
) -> None:
    """A record of the escalation retried after the answer took the item back to work writes
    nothing: the grant stays the item's, with no window, and the sweep leaves it."""
    _slotted(connect, "E")
    escalated = transition(connect, "E", "escalated", release_after=1.0)
    record(connect, escalated, releases=True)
    for state in ("decision", "admitted", "checking"):
        enter(connect, "E", state, releases=False)
    assert _window(connect, "E") == (None, None)
    record(connect, escalated, releases=True)  # the timed-out attempt, finishing late
    record(connect, escalated, releases=False)
    assert _window(connect, "E") == (None, None)
    time.sleep(1.2)
    Scheduler(connect, LANES).sweep()
    assert granted(connect) == ["E"]


@requires_postgres
def test_an_answer_in_time_keeps_the_grant_however_long_the_decision_takes(
    connect: Connect,
) -> None:
    """The answer moves the item out of the escalation before the window ends: the window ending
    while the decision is made (and the sweep running then) gives nothing back, and the item
    goes on with its grant."""
    _slotted(connect, "E")
    enter(connect, "E", "escalated", releases=True, release_after=1.0)
    enter(connect, "E", "decision", releases=False)
    time.sleep(1.2)
    Scheduler(connect, LANES).sweep()
    assert granted(connect) == ["E"]
    enter(connect, "E", "admitted", releases=False)
    assert granted(connect) == ["E"] and _window(connect, "E") == (None, None)


@requires_postgres
def test_an_ended_window_is_given_back_with_no_request_and_never_renewed(
    connect: Connect,
) -> None:
    """The sweep the kernel runs each pass gives back a grant whose window has ended though no
    item asks for a slot; and a next timed stay never renews a window that has ended, nor
    extends one that runs (each stay keeps the earliest)."""
    _slotted(connect, "E")
    enter(connect, "E", "escalated", releases=True, release_after=1.0)
    time.sleep(1.2)
    Scheduler(connect, LANES).sweep()
    assert granted(connect) == []

    _slotted(connect, "F")
    enter(connect, "F", "escalated", releases=True, release_after=1.0)
    first = _window(connect, "F")
    enter(connect, "F", "waiting", releases=True, release_after=3600.0)
    assert _window(connect, "F") == first  # kept, not extended
    time.sleep(1.2)
    enter(connect, "F", "escalated", releases=True, release_after=3600.0)
    assert granted(connect) == []  # ended: given back, not renewed


@requires_postgres
def test_a_window_that_ends_while_the_scheduler_waits_for_the_lane_frees_the_slot(
    connect: Connect,
) -> None:
    """X asks for a slot while E holds one under a one-second window and another grant is
    being made on the lane: the ask waits for the lane's lock, and the window ends meanwhile.
    Once it has the lock, the scheduler reads the window against the clock, not against when
    its transaction began: E's grant is given back and X dispatched, with no second ask."""
    _slotted(connect, "E")
    _slotted(connect, "H")
    queued(connect, "X")
    enter(connect, "E", "escalated", releases=True, release_after=1.0)
    ended = _window(connect, "E")
    assert ended is not None and ended[0] is not None
    scheduler = Scheduler(connect, LANES)
    with connect() as holder:  # a grant on the lane in flight: it holds the lane's lock
        holder.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"lane:{TWO.name}",))
        with ThreadPoolExecutor(max_workers=1) as pool:
            asked = pool.submit(ask, scheduler, "X")
            # X's ask is in its transaction and blocked on the lane's lock, as Postgres shows,
            # while E's window has still to end: its transaction began before the window ended.
            deadline = time.monotonic() + 30
            while not waits_on_lock(connect, holder.info.backend_pid):
                assert time.monotonic() < deadline, "X's ask never waited on the lane's lock"
                assert not asked.done()
                time.sleep(0.02)
            still = holder.execute("SELECT clock_timestamp() < %s", [ended[0]]).fetchone()
            assert still is not None and still[0], "E's window ended before X's ask waited"
            assert not asked.done()
            time.sleep(1.2)  # E's window ends while it waits
            holder.commit()
            assert asked.result(timeout=10)
    assert granted(connect) == ["H", "X"]


class _PausedAfterCleanup:
    """A connection whose session stops for `pause` seconds once it has run the lane's cleanup
    (the scheduler's process descheduled between two statements), as a real one may."""

    def __init__(self, conn: Any, pause: float) -> None:
        self._conn, self._pause = conn, pause

    def __enter__(self) -> _PausedAfterCleanup:
        self._conn.__enter__()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._conn.__exit__(*exc)

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        result = self._conn.execute(query, *args, **kwargs)
        if str(query).startswith("DELETE FROM sortyard.item_slot WHERE lane"):
            time.sleep(self._pause)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


@requires_postgres
def test_a_window_an_uncommitted_answer_is_pausing_never_overbooks_the_lane(
    connect: Connect,
) -> None:
    """E and H hold the two-slot lane, E under a one-second window. The answer to E's escalation
    comes in time and pauses the window, but has not committed when X asks. The scheduler's
    cleanup runs before the window ends and leaves E's grant; its session then stops until the
    window has ended. The held count reads E's window at the same time the cleanup did, so E
    still holds its slot: X is not dispatched, and when the answer commits the lane holds E and
    H, never three items."""
    _slotted(connect, "E")
    _slotted(connect, "H")
    queued(connect, "X")
    enter(connect, "E", "escalated", releases=True, release_after=1.0)
    window = _window(connect, "E")
    assert window is not None and window[0] is not None
    from sortyard.lane.runtime import slot

    scheduler = Scheduler(lambda: _PausedAfterCleanup(connect(), 1.5), LANES)  # type: ignore[arg-type,return-value]
    with connect() as answer:  # the in-time answer: E's window paused, not yet committed
        slot(answer, {"tenant": WS, "item": "E", "state_kind": "decision"}, False)
        early = answer.execute("SELECT clock_timestamp() < %s", [window[0]]).fetchone()
        assert early is not None and early[0], "the answer was not in time"
        dispatched = ask(scheduler, "X")
        answer.commit()
    assert not dispatched
    assert granted(connect) == ["E", "H"]
    assert _window(connect, "E") == (None, window[0])


# sy-scheduler-urgent-first: a queued item whose spec lists it "now" (an urgent fix) takes a
# freed slot before any queued item whose spec does not; within each group, today's order.
NOW = {**SPEC, "list": "now"}
LATER = {**SPEC, "list": "later"}


def queued_with(connect: Connect, item: str, spec: dict[str, Any], **more: Any) -> None:
    """Admit `item` with `spec` through the kernel's own admission, and record it queued."""
    lane = LANES[TWO.name]
    asked = Admission(
        tenant=WS,
        item=item,
        project=PROJECTS[WS],
        title=f"Item {item}",
        lane=lane.name,
        repository=next(iter(lane.repositories)),
        spec=spec,
        **more,
    )
    with connect() as conn:
        assert admit(conn, LANES, asked)
    enter(connect, item, "admitted")


def _hold_both_slots(connect: Connect, scheduler: Scheduler) -> None:
    queued(connect, "BUSY-1", "BUSY-2")
    assert ask(scheduler, "BUSY-1") and ask(scheduler, "BUSY-2")
    for item in ("BUSY-1", "BUSY-2"):
        enter(connect, item, "preflight")


@requires_postgres
def test_case_1_a_freed_slot_goes_to_the_now_item_before_an_older_later_one_blocking_more(
    connect: Connect,
) -> None:
    """CASE 1: two queued items, one listed 'now' and one 'later' that is older and blocks
    more items: the freed slot goes to the 'now' item."""
    scheduler = Scheduler(connect, LANES)
    _hold_both_slots(connect, scheduler)
    queued_with(connect, "ROUTINE", LATER)
    queued(connect, "W1", "W2", blocked_by=("ROUTINE",))
    queued_with(connect, "URGENT", NOW)
    enter(connect, "BUSY-1", "merged")
    # The routine item asks first and is older and held on by two: it still waits.
    assert [ask(scheduler, item) for item in ("ROUTINE", "URGENT")] == [False, True]
    assert ask(scheduler, "ROUTINE") is False
    assert "URGENT" in granted(connect) and "ROUTINE" not in granted(connect)
    # The next freed slot goes to the routine one.
    enter(connect, "BUSY-2", "merged")
    assert ask(scheduler, "ROUTINE")


@requires_postgres
def test_case_2_among_now_items_and_among_the_rest_the_order_is_held_first_then_position(
    connect: Connect,
) -> None:
    """CASE 2: among 'now' items, and among the rest, most blocked-on first, then position."""
    scheduler = Scheduler(connect, LANES)
    _hold_both_slots(connect, scheduler)
    queued_with(connect, "N-OLD", NOW)
    queued_with(connect, "N-HELD", NOW)
    queued(connect, "N-WAITER", blocked_by=("N-HELD",))
    queued_with(connect, "N-NEW", NOW)
    queued_with(connect, "R-OLD", LATER)
    queued(connect, "R-HELD")  # no list: routine
    queued(connect, "R-WAITER", blocked_by=("R-HELD",))
    everyone = ["R-WAITER", "R-HELD", "R-OLD", "N-NEW", "N-WAITER", "N-HELD", "N-OLD"]
    # BUSY-1 keeps its slot; one slot frees at a time, and every queued item asks for it,
    # newest first, until one is granted. That one merges and frees it for the next.
    enter(connect, "BUSY-2", "merged")
    order: list[str] = []
    for _ in everyone:
        taken = [item for item in everyone if item not in order and ask(scheduler, item)]
        assert len(taken) == 1, taken
        order += taken
        enter(connect, taken[0], "preflight")
        enter(connect, taken[0], "merged")
    assert order == [
        *("N-HELD", "N-OLD", "N-NEW"),  # 'now': the one held on first, then position
        *("R-HELD", "N-WAITER", "R-OLD", "R-WAITER"),  # the rest: the same rule
    ]


@requires_postgres
def test_case_3_a_now_item_whose_blockers_are_unmerged_is_not_dispatched(
    connect: Connect,
) -> None:
    """CASE 3: a 'now' item blocked by an unmerged item is not dispatched; the slot goes to
    the ready routine item, and the 'now' item goes once its blocker merges."""
    scheduler = Scheduler(connect, LANES)
    _hold_both_slots(connect, scheduler)
    queued(connect, "BLOCKER")
    queued_with(connect, "URGENT", NOW, blocked_by=("BLOCKER",))
    queued_with(connect, "ROUTINE", LATER)
    enter(connect, "BUSY-1", "merged")
    assert [ask(scheduler, item) for item in ("URGENT", "ROUTINE")] == [False, False]
    assert ask(scheduler, "BLOCKER")  # held on by URGENT, the first ready one
    enter(connect, "BLOCKER", "preflight")
    enter(connect, "BUSY-2", "merged")
    assert [ask(scheduler, item) for item in ("URGENT", "ROUTINE")] == [False, True]
    enter(connect, "ROUTINE", "preflight")
    enter(connect, "BLOCKER", "merged")
    assert ask(scheduler, "URGENT")
