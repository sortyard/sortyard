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

import pytest

from sortyard.kernel.asks import REROUTE, asked, open_asks
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.scheduler import Scheduler
from tests.api_harness import WS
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
    with connect() as conn:
        (first, _) = open_asks(conn, WS, PROJECT)
    assert (first["item_id"], first["held"], first["held_ids"]) == ("A", 2, ["B", "D"])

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
