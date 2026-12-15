"""Acceptance (sy-notify-outbox): the notification outbox's durable trigger (SY-DEC-042 (5).6).

An outbox row is written by sortyard.record_item_transition in the same transaction as the
ledger Event that enters a person-owned state (CASES 1-6, through the kernel's own
`Ledger.record`); sortyard.api.notify_outbox reads and drains the rows (CASES 7-8); the API
service runs the terminal drain at start (CASE 9). The database is a fresh migrated Postgres.
"""

from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Iterator
from typing import Any

import psycopg
import psycopg.conninfo
import pytest
from psycopg.types.json import Jsonb

from sortyard.api import notify_outbox
from sortyard.kernel import states
from sortyard.kernel.ledger import Ledger, event_for
from sortyard.services import api as api_service
from tests.api_harness import INSTALLATION, OTHER_WS, WS
from tests.pg import migrated_database, requires_postgres

ENTERED = "2026-12-14T10:00:00+00:00"
TABLE = states.load(states.shipped_text())


@pytest.fixture
def connect() -> Iterator[Any]:
    """A fresh migrated database with two tenants; yields how to connect to it."""
    for database in migrated_database():
        opener = functools.partial(
            psycopg.connect, psycopg.conninfo.make_conninfo(dbname=database.name)
        )
        with opener(autocommit=True) as conn:
            conn.execute(
                "INSERT INTO sortyard.installation (doc) VALUES (%s)", [Jsonb(INSTALLATION)]
            )
            for tenant in (WS, OTHER_WS):
                doc = {"id": tenant, "installation_id": INSTALLATION["id"], "name": tenant}
                conn.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(doc)])
        yield opener


class Item:
    """One item, moved through states by `Ledger.record` as the item workflow's record step
    does: each call is the next transition, from the state it was in."""

    def __init__(
        self, connect: Any, item: str = "ITEM-1", tenant: str = WS, table: Any = TABLE
    ) -> None:
        self.books = Ledger(connect)
        self.item, self.tenant, self.table = item, tenant, table
        self.sequence = 0
        self.state: str | None = None
        self.books.create_item(tenant=tenant, item=item, project="proj-a", title=item)

    def transition(self, state: str, *, resumed: bool = False, **fields: Any) -> dict[str, Any]:
        declared = self.table.state(state)
        return {
            "item": self.item,
            "tenant": self.tenant,
            "sequence": self.sequence + 1,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": ENTERED,
            "from_state": self.state,
            "from_kind": self.table.state(self.state).kind if self.state else None,
            "cause": "start" if self.state is None else "outcome",
            "dispatch": self.sequence + 1,
            "resumed": resumed,
            **fields,
        }

    def to(self, state: str, *, resumed: bool = False, **fields: Any) -> dict[str, Any]:
        moved = self.transition(state, resumed=resumed, **fields)
        self.books.record(moved)
        self.sequence, self.state = moved["sequence"], state
        return moved


def event_seq(connect: Any, moved: dict[str, Any]) -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT seq FROM sortyard.event WHERE id = %s", [event_for(moved)["id"]]
        ).fetchone()
    assert row is not None
    return int(row[0])


def rows(connect: Any, item: str = "ITEM-1") -> list[tuple[Any, ...]]:
    with connect() as conn:
        found: list[tuple[Any, ...]] = conn.execute(
            "SELECT kind, item_id, state, seq, drained_as FROM sortyard.notify_outbox"
            " WHERE item_id = %s ORDER BY seq",
            [item],
        ).fetchall()
    return found


def counts(connect: Any) -> tuple[int, int]:
    with connect() as conn:
        events = conn.execute("SELECT count(*) FROM sortyard.event").fetchone()
        outbox = conn.execute("SELECT count(*) FROM sortyard.notify_outbox").fetchone()
    assert events is not None and outbox is not None
    return int(events[0]), int(outbox[0])


@requires_postgres
def test_case1_escalation_writes_one_row_with_the_event(connect: Any) -> None:
    item = Item(connect)
    item.to("admitted")
    escalated = item.to("escalated")
    seq = event_seq(connect, escalated)
    assert rows(connect) == [("escalation", "ITEM-1", "escalated", seq, None)]
    with connect() as conn:
        columns = {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = 'sortyard' AND table_name = 'notify_outbox'"
            ).fetchall()
        }
    assert not {"recipient", "address", "answer"} & columns
    assert not any(c.startswith(("recipient", "address", "answer")) for c in columns)


@requires_postgres
def test_case1_the_row_and_the_event_are_one_transaction(connect: Any) -> None:
    # The write is in the function: a transaction that records the transition and then rolls
    # back leaves neither the Event nor the row; committed, both.
    item = Item(connect)
    item.to("admitted")
    moved = item.transition("escalated")
    before = counts(connect)
    with connect() as conn:
        conn.execute(
            "SELECT sortyard.record_item_transition(%s, %s)",
            [Jsonb(moved), Jsonb(event_for(moved))],
        )
        inside = conn.execute("SELECT count(*) FROM sortyard.notify_outbox").fetchone()
        assert inside is not None and int(inside[0]) == before[1] + 1
        conn.rollback()
    assert counts(connect) == before


@requires_postgres
def test_case2_recording_again_leaves_one_row(connect: Any) -> None:
    item = Item(connect)
    item.to("admitted")
    escalated = item.to("escalated")
    item.books.record(escalated)
    assert len(rows(connect)) == 1


@requires_postgres
def test_case3_work_and_decision_states_write_no_row(connect: Any) -> None:
    item = Item(connect)
    item.to("admitted")
    item.to("building")
    item.to("decision")
    assert TABLE.state("building").owner != "person"
    assert TABLE.state("decision").owner == "decision-service"
    assert rows(connect) == []


@requires_postgres
def test_case4_a_resumed_escalation_writes_no_second_row(connect: Any) -> None:
    item = Item(connect)
    item.to("admitted")
    first = item.to("escalated")
    item.to("decision")
    item.to("escalated", resumed=True)
    assert [r[3] for r in rows(connect)] == [event_seq(connect, first)]
    item.to("decision")
    item.to("building")
    item.to("decision")
    again = item.to("escalated")
    assert [r[3] for r in rows(connect)] == [event_seq(connect, first), event_seq(connect, again)]
    assert event_seq(connect, again) > event_seq(connect, first)


# A table with a person-owned state other than escalated: a person approves the build.
APPROVING = """
[states.approving]
owner = "person"
limit = "24h"
default = { to = "decision", action = "unanswered" }
reason = "person-must-answer"
next = { answered = "decision" }
"""


@requires_postgres
def test_case5_another_person_owned_state_writes_a_decision_row(connect: Any) -> None:
    shipped = states.shipped_text()
    reach = 'next = { dispatched = "building" }'
    assert reach in shipped
    table = states.load(
        shipped.replace(reach, 'next = { dispatched = "building", approval = "approving" }')
        + APPROVING
    )
    assert table.state("approving").owner == "person"
    item = Item(connect, table=table)
    item.to("admitted")
    approving = item.to("approving")
    assert rows(connect) == [
        ("decision", "ITEM-1", "approving", event_seq(connect, approving), None)
    ]


@requires_postgres
def test_case6_a_refused_transition_leaves_no_event_and_no_row(connect: Any) -> None:
    item = Item(connect)
    item.to("admitted")
    before = counts(connect)
    gap = item.transition("escalated", sequence=item.sequence + 2)
    with pytest.raises(psycopg.Error, match="cannot record"):
        item.books.record(gap)
    assert counts(connect) == before


@requires_postgres
def test_case7_drain_ended_drains_ended_stays_only(connect: Any) -> None:
    # moved: escalated, then a work state.
    moved = Item(connect, "MOVED")
    moved.to("admitted")
    moved.to("escalated")
    moved.to("decision")
    moved.to("building")
    # superseded: escalated twice; the first row is superseded, the second is open.
    superseded = Item(connect, "SUPERSEDED")
    superseded.to("admitted")
    superseded.to("escalated")
    superseded.to("decision")
    superseded.to("building")
    superseded.to("decision")
    superseded.to("escalated")
    # ended: escalated, then withdrawn.
    ended = Item(connect, "ENDED")
    ended.to("admitted")
    ended.to("escalated")
    ended.to("decision")
    ended.to("withdrawn")
    # staying: still escalated.
    staying = Item(connect, "STAYING")
    staying.to("admitted")
    staying.to("escalated")
    # passing: in a decision pass entered from the stay.
    passing = Item(connect, "PASSING")
    passing.to("admitted")
    passing.to("escalated")
    passing.to("decision")

    with connect() as conn:
        assert notify_outbox.drain_ended(conn) == 3
    assert [r[4] for r in rows(connect, "MOVED")] == ["drained_ended"]
    assert [r[4] for r in rows(connect, "SUPERSEDED")] == ["drained_ended", None]
    assert [r[4] for r in rows(connect, "ENDED")] == ["drained_ended"]
    assert [r[4] for r in rows(connect, "STAYING")] == [None]
    assert [r[4] for r in rows(connect, "PASSING")] == [None]
    with connect() as conn:
        assert notify_outbox.drain_ended(conn) == 0


@requires_postgres
def test_case8_drain_once_and_undrained_per_workspace(connect: Any) -> None:
    first = Item(connect, "A")
    first.to("admitted")
    a = first.to("escalated")
    second = Item(connect, "B")
    second.to("admitted")
    b = second.to("escalated")
    other = Item(connect, "C", tenant=OTHER_WS)
    other.to("admitted")
    other.to("escalated")
    with connect() as conn:
        listed = notify_outbox.undrained(conn, WS)
        assert [(r["item_id"], r["seq"]) for r in listed] == [
            ("A", event_seq(connect, a)),
            ("B", event_seq(connect, b)),
        ]
        assert {r["workspace_id"] for r in listed} == {WS}
        assert notify_outbox.drain(conn, WS, "A", event_seq(connect, a), "prepared") is True
    with connect() as conn:
        drained = conn.execute(
            "SELECT drained_as, drained_at FROM sortyard.notify_outbox WHERE item_id = 'A'"
        ).fetchone()
        assert drained is not None and drained[0] == "prepared"
        assert notify_outbox.drain(conn, WS, "A", event_seq(connect, a), "prepared") is False
        again = conn.execute(
            "SELECT drained_as, drained_at FROM sortyard.notify_outbox WHERE item_id = 'A'"
        ).fetchone()
        assert again == drained
        assert [r["item_id"] for r in notify_outbox.undrained(conn, WS)] == ["B"]
        assert [r["item_id"] for r in notify_outbox.undrained(conn, OTHER_WS)] == ["C"]
        with pytest.raises(ValueError):
            notify_outbox.drain(conn, WS, "B", event_seq(connect, b), "sent")  # type: ignore[arg-type]


@requires_postgres
def test_case9_the_api_service_drains_ended_rows_at_start(
    connect: Any, caplog: pytest.LogCaptureFixture
) -> None:
    item = Item(connect)
    item.to("admitted")
    item.to("escalated")
    item.to("decision")
    item.to("withdrawn")
    stop = threading.Event()
    with caplog.at_level(logging.INFO, logger="sortyard.api"):
        # An hour between ticks: what is drained when it returns, the start drained.
        thread = api_service.start_outbox_drain(
            connect, {"SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS": "3600"}, stop
        )
    try:
        assert [r[4] for r in rows(connect)] == ["drained_ended"]
        assert thread.daemon and thread.is_alive()
        assert "drained 1 ended row" in caplog.text
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive()


@pytest.mark.parametrize(
    "value", ["nan", "NaN", "inf", "-inf", "Infinity", "0", "-1", "1e400", "1e300", "soon"]
)
def test_case9_a_drain_interval_that_is_not_a_finite_positive_wait_is_refused_before_start(
    value: str,
) -> None:
    """nan would spin the drain with no wait, inf or a wait above threading.TIMEOUT_MAX would
    end its thread on OverflowError: each is refused before the first drain runs."""
    ran: list[int] = []

    def connect() -> Any:
        ran.append(1)
        raise AssertionError("the drain ran with an interval it should have refused")

    with pytest.raises(ValueError, match="SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS"):
        api_service.start_outbox_drain(connect, {"SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS": value})
    assert ran == []


def test_case9_the_drain_interval_defaults_to_60_seconds() -> None:
    assert api_service.drain_interval({}) == 60.0
    assert api_service.drain_interval({"SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS": ""}) == 60.0
    assert api_service.drain_interval({"SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS": "0.5"}) == 0.5
