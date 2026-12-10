"""Acceptance (SY-DEC-040's I117 amendment, P4): what holds the most work is dispatched and asked
first, and every ask names who is asked.

The scheduler, admission, the ledger and the asks read are real, on a fresh Postgres; items
move as their workflow would move them (the record step's own database call).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from psycopg.types.json import Jsonb

from sortyard.kernel.asks import REROUTE, asked, open_asks
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.preflight import CAPACITY_NEED
from sortyard.kernel.scheduler import Scheduler
from tests.api_harness import WS, project
from tests.kernel_db import PROJECTS, Connect, admitted, database, enter
from tests.pg import requires_postgres
from tests.worker_harness import LANE

ONE = replace(LANE, slots=1)
LANES = {ONE.name: ONE}
PROJECT = PROJECTS[WS]
ESCALATED = ("preflight", "building", "decision", "escalated")


@pytest.fixture
def connect() -> Iterator[Connect]:
    yield from database()


def queued(connect: Connect, *items: str, **more: Any) -> None:
    for item in items:
        admitted(connect, LANES, item, lane=ONE.name, **more)
        enter(connect, item, "admitted")


def ask(scheduler: Scheduler, item: str) -> bool:
    reply = scheduler({"tenant": WS, "item": item, "state": "admitted", "dispatch": 1})
    return reply is not None


def escalate(connect: Connect, item: str) -> None:
    for state in ESCALATED:
        enter(connect, item, state)


@requires_postgres
def test_the_blocker_of_two_queued_items_is_dispatched_first_whatever_its_position(
    connect: Connect,
) -> None:
    """With three queued items where one blocks the other two, the blocker is dispatched first,
    though it was admitted last; and among dispatchable items the one most others wait on
    (transitively) goes before one admitted earlier that holds nothing."""
    scheduler = Scheduler(connect, LANES)
    # A blocks B and C; A is withdrawn and A2, admitted last, replaces it: B and C wait on A2.
    queued(connect, "A")
    queued(connect, "B", "C", blocked_by=("A",))
    assert ask(scheduler, "A")
    for state in ("preflight", "withdrawn"):
        enter(connect, "A", state)
    queued(connect, "A2", replaces="A")
    assert [ask(scheduler, item) for item in ("B", "C", "A2")] == [False, False, True]
    enter(connect, "A2", "preflight")
    enter(connect, "A2", "merged")
    # B and C, now free, go in the order they were admitted.
    assert [ask(scheduler, item) for item in ("C", "B")] == [False, True]


@requires_postgres
def test_with_free_slots_for_all_the_ready_items_go_in_held_first_order(
    connect: Connect,
) -> None:
    """Three free slots; A holds two items, B one, C none. Asked C, B, A in one pass, only A is
    dispatched (nothing is granted ahead of its ask); then B, then C."""
    three = replace(LANE, slots=3)
    lanes = {three.name: three}
    scheduler = Scheduler(connect, lanes)
    for item in "ABC":
        admitted(connect, lanes, item, lane=three.name)
        enter(connect, item, "admitted")
    for item, blocker in (("A1", "A"), ("A2", "A"), ("B1", "B")):
        admitted(connect, lanes, item, lane=three.name, blocked_by=(blocker,))
        enter(connect, item, "admitted")
    assert [ask(scheduler, item) for item in "CBA"] == [False, False, True]
    enter(connect, "A", "preflight")
    assert [ask(scheduler, item) for item in "CB"] == [False, True]
    enter(connect, "B", "preflight")
    assert ask(scheduler, "C")


@requires_postgres
def test_among_dispatchable_items_the_one_most_others_wait_on_goes_first(
    connect: Connect,
) -> None:
    scheduler = Scheduler(connect, LANES)
    queued(connect, "P")  # admitted first, holds nothing
    queued(connect, "Q")  # holds R directly and S through R
    queued(connect, "R", blocked_by=("Q",))
    queued(connect, "S", blocked_by=("R",))
    # Asked in admission order: P is not dispatched, Q is (one slot).
    assert [ask(scheduler, item) for item in "PQ"] == [False, True]
    enter(connect, "Q", "preflight")
    enter(connect, "Q", "merged")
    # Q merged: R holds S, P holds nothing, so R goes before P.
    assert [ask(scheduler, item) for item in "PR"] == [False, True]


@requires_postgres
def test_an_escalated_blocker_shows_its_held_items_and_the_asks_are_ranked_by_them(
    connect: Connect,
) -> None:
    """An escalated item that blocks others shows the held count and the held ids; the list of
    open asks is ordered by that count, and every ask names who is asked."""
    queued(connect, "X")  # escalated first, holds nothing
    queued(connect, "A")
    queued(connect, "B", blocked_by=("A",))
    queued(connect, "C", blocked_by=("B",))
    queued(connect, "D", blocked_by=("B",))
    queued(connect, "E", blocked_by=("C",))
    escalate(connect, "X")
    escalate(connect, "A")
    with connect() as conn:
        asks = open_asks(conn, WS, PROJECT)
    assert [(a["item_id"], a["held"], a["held_ids"]) for a in asks] == [
        ("A", 4, ["B", "C", "D", "E"]),
        ("X", 0, []),
    ]
    assert all(a["asked"] == ["operator"] and a["state"] == "escalated" for a in asks)
    # An ended item waits on nothing, and what waits only through it is not counted.
    for state in ("preflight", "withdrawn"):
        enter(connect, "C", state)
    # E, queued behind the withdrawn C, now asks too (cause blocker-withdrawn), holding nothing.
    with connect() as conn:
        (first, _, behind) = open_asks(conn, WS, PROJECT)
    assert (first["item_id"], first["held"], first["held_ids"]) == ("A", 2, ["B", "D"])
    assert (behind["item_id"], behind["cause"], behind["blockers"]) == (
        "E",
        "blocker-withdrawn",
        ["C"],
    )

    # The escalation Event names who is asked and what waits behind the item.
    with connect() as conn:
        row = conn.execute(
            "SELECT sequence FROM sortyard.item WHERE workspace_id = %s AND id = 'A'", (WS,)
        ).fetchone()
    assert row is not None
    sequence = row[0]
    transition = {
        "item": "A",
        "tenant": WS,
        "sequence": sequence,
        "state": "escalated",
        "state_kind": "decision",
        "owner": "person",
        "limit": None,
        "reason": None,
        "entered_at": datetime.now(UTC).isoformat(),
        "from_state": "decision",
        "from_kind": "decision",
        "cause": "outcome",
        "dispatch": sequence,
        "attempt": 1,
        "action": None,
        "detail": {},
        "deadline": None,
    }
    Ledger(connect).escalate(transition, {"person_must_answer": True})
    with connect() as conn:
        (facts,) = [
            r[0]
            for r in conn.execute(
                "SELECT doc->'facts' FROM sortyard.event"
                " WHERE doc->'transition'->>'name' = 'escalation'"
                "   AND doc->>'id' LIKE %s",
                ("%-escalation",),
            ).fetchall()
        ]
    assert facts == {
        "asked": ["operator"],
        "held": 2,
        "held_ids": ["B", "D"],
        "person_must_answer": True,
    }


@requires_postgres
def test_unanswered_after_two_hours_the_ask_names_the_next_role_as_well(
    connect: Connect,
) -> None:
    queued(connect, "A")
    escalate(connect, "A")
    with connect() as conn:
        now = conn.execute("SELECT now()").fetchone()[0]  # type: ignore[index]
        assert [a["asked"] for a in open_asks(conn, WS, PROJECT, now)] == [["operator"]]
        later = now + REROUTE - timedelta(minutes=1)
        assert [a["asked"] for a in open_asks(conn, WS, PROJECT, later)] == [["operator"]]
        later = now + REROUTE + timedelta(seconds=1)
        assert [a["asked"] for a in open_asks(conn, WS, PROJECT, later)] == [["operator", "admin"]]
        # The route has two roles: a longer wait asks no one more.
        much_later = now + 10 * REROUTE
        assert [a["asked"] for a in open_asks(conn, WS, PROJECT, much_later)] == [
            ["operator", "admin"]
        ]


def test_the_route_is_the_operator_then_the_admin_every_two_hours() -> None:
    start = datetime(2026, 12, 6, tzinfo=UTC)
    assert timedelta(hours=2) == REROUTE
    assert asked(start, start) == ["operator"]
    assert asked(start, start + timedelta(hours=1, minutes=59)) == ["operator"]
    assert asked(start, start + timedelta(hours=2)) == ["operator", "admin"]
    assert asked(start, start - timedelta(hours=1)) == ["operator"]  # clock skew asks no less


def test_the_wait_is_elapsed_time_across_a_daylight_saving_change() -> None:
    """Two times in one zone are an hour apart across the spring-forward, not two."""
    zone = ZoneInfo("America/New_York")
    opened = datetime(2026, 3, 8, 1, 30, tzinfo=zone)
    assert asked(opened, datetime(2026, 3, 8, 3, 30, tzinfo=zone)) == ["operator"]
    assert asked(opened, datetime(2026, 3, 8, 4, 30, tzinfo=zone)) == ["operator", "admin"]


@requires_postgres
def test_an_ask_shows_no_item_of_another_project(connect: Connect) -> None:
    """What waits behind an ask is read within its project: an item of another project blocked
    by it is neither counted nor named; an item of this project that waits on it through that
    one is (the link is followed, the other project's item is not shown)."""
    with connect() as conn:
        other = {**project("proj-other"), "workspace_id": WS}
        conn.execute("INSERT INTO sortyard.project (doc) VALUES (%s)", [Jsonb(other)])
    queued(connect, "A")
    queued(connect, "B", blocked_by=("A",))
    ledger = Ledger(connect)
    ledger.create_item(tenant=WS, item="Z", project="proj-other", title="Item Z")
    ledger.link(tenant=WS, item="Z", blocked_by="A")
    enter(connect, "Z", "admitted")
    queued(connect, "Y", blocked_by=("Z",))  # of this project, held through Z
    escalate(connect, "A")
    with connect() as conn:
        (only,) = open_asks(conn, WS, PROJECT)
    assert (only["item_id"], only["held"], only["held_ids"]) == ("A", 2, ["B", "Y"])
    with connect() as conn:
        sequence = conn.execute(
            "SELECT sequence FROM sortyard.item WHERE workspace_id = %s AND id = 'A'", (WS,)
        ).fetchone()[0]  # type: ignore[index]
    at = datetime.now(UTC).isoformat()
    transition = {"item": "A", "tenant": WS, "sequence": sequence, "state": "escalated"}
    transition |= {"state_kind": "decision", "owner": "person", "limit": None, "reason": None}
    transition |= {"entered_at": at, "from_state": "decision", "cause": "outcome"}
    Ledger(connect).escalate(transition, {"person_must_answer": True})
    with connect() as conn:
        (facts,) = [
            r[0]
            for r in conn.execute(
                "SELECT doc->'facts' FROM sortyard.event WHERE transition = 'escalation'"
            ).fetchall()
        ]
    assert (facts["held"], facts["held_ids"]) == (2, ["B", "Y"])


@requires_postgres
def test_a_stay_resumed_after_a_request_keeps_its_ask_open_since_it_began(
    connect: Connect,
) -> None:
    queued(connect, "A")
    escalate(connect, "A")
    with connect() as conn:
        row = conn.execute(
            "SELECT sequence, entered_at FROM sortyard.item WHERE workspace_id = %s AND id = 'A'",
            (WS,),
        ).fetchone()
    assert row is not None
    dispatch, began = row
    # A request that changes nothing: put to the decision, then the same stay resumes.
    enter(connect, "A", "decision", cause="request")
    enter(connect, "A", "escalated", dispatch=dispatch, cause="request")
    with connect() as conn:
        (ask_,) = open_asks(conn, WS, PROJECT, began + REROUTE + timedelta(seconds=1))
    assert datetime.fromisoformat(ask_["entered_at"]) == began
    assert ask_["asked"] == ["operator", "admin"]


@requires_postgres
def test_a_refused_cleanup_is_an_open_ask_that_reaches_the_admin(connect: Connect) -> None:
    """An ended item whose Job cleanup was refused is escalated; it stays an open ask, and two
    hours on the admin is asked as well."""
    queued(connect, "A")
    for state in ("preflight", "withdrawn"):
        sequence = enter(connect, "A", state)
    # The item ended past the cleanup's grace before the refusal was escalated: the ask opens
    # at the escalation, not at the end the Event is dated by.
    ended = datetime.now(UTC) - timedelta(minutes=20)
    with connect() as conn:
        assert open_asks(conn, WS, PROJECT) == []
    transition = {
        "item": "A",
        "tenant": WS,
        "sequence": sequence,
        "state": "withdrawn",
        "state_kind": "terminal",
        "owner": None,
        "limit": None,
        "reason": None,
        "entered_at": ended.isoformat(),
        "from_state": "preflight",
        "from_kind": "work",
        "cause": "outcome",
        "dispatch": sequence,
        "attempt": 1,
        "action": None,
        "detail": {},
        "deadline": None,
    }
    Ledger(connect).escalate(transition, {"job_cleanup_refused": "forbidden", "jobs": "a"})
    escalated = ended + timedelta(minutes=20)
    with connect() as conn:
        (now,) = open_asks(conn, WS, PROJECT, escalated + timedelta(minutes=1))
        assert (now["item_id"], now["state"], now["asked"]) == ("A", "withdrawn", ["operator"])
        assert datetime.fromisoformat(now["entered_at"]) >= escalated
        (early,) = open_asks(conn, WS, PROJECT, ended + REROUTE + timedelta(seconds=1))
        assert early["asked"] == ["operator"]
        opened = datetime.fromisoformat(now["entered_at"])
        (later,) = open_asks(conn, WS, PROJECT, opened + REROUTE + timedelta(seconds=1))
        assert later["asked"] == ["operator", "admin"]


@requires_postgres
def test_a_capacity_wait_escalated_to_the_operator_is_an_open_ask_that_reaches_the_admin(
    connect: Connect,
) -> None:
    """An item waiting on its lane's model capacity, escalated to the operator, is an open ask
    while it waits, from the escalation; two hours on the admin is asked as well."""
    queued(connect, "A")
    queued(connect, "B", blocked_by=("A",))
    enter(connect, "A", "preflight")
    wait = {"need": CAPACITY_NEED, "reset": None, "until": None, "at_limit": "closed"}
    sequence = enter(connect, "A", "waiting", detail=wait)
    with connect() as conn:
        assert open_asks(conn, WS, PROJECT) == []  # not escalated (yet)
    transition = {"item": "A", "tenant": WS, "sequence": sequence, "state": "waiting"}
    transition |= {"state_kind": "need", "owner": None, "limit": None, "reason": None}
    transition |= {"entered_at": datetime.now(UTC).isoformat(), "from_state": "preflight"}
    transition |= {"cause": "outcome", "detail": wait}
    Ledger(connect).escalate(transition, {**wait, "lane": ONE.name}, f"{ONE.name}@hour")
    with connect() as conn:
        (ask_,) = open_asks(conn, WS, PROJECT)
        assert (ask_["item_id"], ask_["held_ids"], ask_["asked"]) == ("A", ["B"], ["operator"])
        opened = datetime.fromisoformat(ask_["entered_at"])
        (later,) = open_asks(conn, WS, PROJECT, opened + REROUTE + timedelta(seconds=1))
        assert later["asked"] == ["operator", "admin"]
    enter(connect, "A", "preflight")  # the wait ended: nothing is asked
    with connect() as conn:
        assert open_asks(conn, WS, PROJECT) == []


@requires_postgres
def test_an_output_unavailable_ask_is_put_to_the_lanes_resolver_not_the_route(
    connect: Connect,
) -> None:
    """A fault of the pipeline (sy-red-carries-failure): the escalated stay's question has the
    cause output-unavailable and names the lane's resolver, who is asked, however long it waits;
    the escalation's facts say so too."""
    queued(connect, "A")
    for state in ("preflight", "building", "checking", "decision"):
        enter(connect, "A", state)
    question = {"cause": "output-unavailable", "detail": {"resolver": "platform"}}
    detail = {"need": "person", "question": question}
    enter(connect, "A", "escalated", detail=detail)
    with connect() as conn:
        now = conn.execute("SELECT now()").fetchone()[0]  # type: ignore[index]
        for at in (now, now + 10 * REROUTE):
            assert [a["asked"] for a in open_asks(conn, WS, PROJECT, at)] == [["platform"]]
