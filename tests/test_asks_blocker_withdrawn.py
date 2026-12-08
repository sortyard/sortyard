"""Acceptance (sy-blocker-withdrawn-ask; SY-DEC-040 section 4 step 5): an item queued behind a
blocked_by item that ended withdrawn is asked about, instead of waiting for ever.

Through the API (admitItem, listProjectAsks, amendItem, getItem): the project's open asks list
the queued item with the cause `blocker-withdrawn` and the withdrawn blockers, routed and
ranked as every other ask; relinking it (its inputs, or a replacement admitted) or withdrawing
it closes the ask, and once relinked the scheduler dispatches it. Items move as their workflow
would move them (the record step's own database call), as in the other API tests.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sortyard.api import handlers
from sortyard.kernel.asks import REROUTE
from sortyard.kernel.scheduler import Scheduler
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.kernel_db import SPEC, enter
from tests.pg import requires_postgres
from tests.worker_harness import LANE

pytestmark = requires_postgres

CAUSE = "blocker-withdrawn"


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))


def admit(api: Api, item: str, *blocked_by: str, replaces: str | None = None) -> None:
    body: dict[str, Any] = {
        "id": item,
        "project_id": "proj-a",
        "title": item,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
        "blocked_by": list(blocked_by),
    }
    if replaces is not None:
        body["replaces"] = replaces
    reply = api.ws("POST", "/items", "operator", body)
    assert reply.status == 201, reply.body
    enter(api.db, item, "admitted")  # its workflow's first record: queued


def withdraw(api: Api, item: str, **fields: Any) -> None:
    """The item ends withdrawn, as its workflow records it after a person's withdraw."""
    enter(api.db, item, "decision")
    enter(api.db, item, "withdrawn", **fields)


def merge(api: Api, item: str) -> None:
    enter(api.db, item, "building")
    enter(api.db, item, "merged")


def asks(api: Api) -> list[dict[str, Any]]:
    reply = api.ws("GET", "/projects/proj-a/asks", "viewer")
    assert reply.status == 200, reply.body
    return list(reply.body["asks"])


def entered(api: Api, item: str) -> datetime:
    with api.db() as conn:
        row = conn.execute(
            "SELECT entered_at FROM sortyard.item WHERE workspace_id = %s AND id = %s", (WS, item)
        ).fetchone()
    assert row is not None
    return row[0]  # type: ignore[no-any-return]


def dispatched(api: Api, item: str) -> bool:
    scheduler = Scheduler(api.db, {LANE.name: LANE})
    return scheduler({"tenant": WS, "item": item, "state": "admitted", "dispatch": 1}) is not None


def test_case_1_a_queued_item_behind_a_withdrawn_blocker_is_asked_about(api: Api) -> None:
    admit(api, "B")
    admit(api, "A", "B")
    admit(api, "H", "A")  # waits on A: A's ask holds it
    assert asks(api) == []
    withdraw(api, "B")

    (ask,) = asks(api)
    assert ask["item_id"] == "A"
    assert ask["cause"] == CAUSE
    assert ask["blockers"] == ["B"]
    assert ask["state"] == "admitted"
    assert ask["asked"] == ["operator"]
    assert (ask["held"], ask["held_ids"]) == (1, ["H"])
    assert ask["answers"] == []
    assert datetime.fromisoformat(ask["entered_at"]) == entered(api, "B")

    # Unanswered past REROUTE (its blocker withdrawn that long ago), the admin is asked as well.
    admit(api, "B2")
    admit(api, "A2", "B2")
    long_ago = datetime.now(UTC) - REROUTE - timedelta(minutes=5)
    withdraw(api, "B2", entered_at=long_ago.isoformat())
    by_id = {ask["item_id"]: ask for ask in asks(api)}
    assert by_id["A2"]["asked"] == ["operator", "admin"]
    assert (by_id["A2"]["cause"], by_id["A2"]["blockers"]) == (CAUSE, ["B2"])
    assert by_id["A"]["asked"] == ["operator"]


def test_case_2_relinking_through_inputs_closes_the_ask_and_the_item_is_dispatched(
    api: Api,
) -> None:
    admit(api, "M")
    admit(api, "B")
    admit(api, "A", "M", "B")
    assert dispatched(api, "M")
    merge(api, "M")
    withdraw(api, "B")
    assert [ask["item_id"] for ask in asks(api)] == ["A"]
    assert not dispatched(api, "A")  # only a merge clears a link

    reply = api.ws(
        "POST", "/items/A/inputs", "operator", {"reason": "B was withdrawn", "blocked_by": ["M"]}
    )
    assert reply.status == 200, reply.body
    assert asks(api) == []
    assert dispatched(api, "A")


def test_case_3_admitting_a_replacement_moves_the_link_and_closes_the_ask(api: Api) -> None:
    admit(api, "B")
    admit(api, "A", "B")
    withdraw(api, "B")
    assert [ask["item_id"] for ask in asks(api)] == ["A"]

    admit(api, "C", replaces="B")
    got = api.ws("GET", "/items/A", "viewer")
    assert got.status == 200, got.body
    assert got.body["blocked_by"] == ["C"]
    assert asks(api) == []
    assert not dispatched(api, "A")  # it waits on C


def test_case_4_withdrawing_the_item_closes_the_ask(api: Api) -> None:
    admit(api, "B")
    admit(api, "A", "B")
    withdraw(api, "B")
    assert [ask["item_id"] for ask in asks(api)] == ["A"]
    withdraw(api, "A")
    assert asks(api) == []


def test_case_5_no_ask_for_merged_running_or_queued_blockers_nor_transitively(
    api: Api,
) -> None:
    admit(api, "M")
    admit(api, "R")
    admit(api, "Q")
    admit(api, "A", "M", "R", "Q")
    merge(api, "M")
    enter(api.db, "R", "building")
    assert asks(api) == []

    # A waits on B, B on withdrawn W: B asks, A does not.
    admit(api, "W")
    admit(api, "B", "W")
    admit(api, "A2", "B")
    withdraw(api, "W")
    (ask,) = asks(api)
    assert (ask["item_id"], ask["cause"], ask["blockers"]) == ("B", CAUSE, ["W"])
    assert (ask["held"], ask["held_ids"]) == (1, ["A2"])


def test_case_6_the_ranking_by_held_then_age_includes_the_new_asks(api: Api) -> None:
    # E escalates first: an ask holding nothing.
    admit(api, "E")
    for state in ("preflight", "building", "decision", "escalated"):
        enter(api.db, "E", state)
    # Z asks later, holding nothing.
    admit(api, "WZ")
    admit(api, "Z", "WZ")
    withdraw(api, "WZ")
    # X asks last, holding one item.
    admit(api, "WX")
    admit(api, "X", "WX")
    admit(api, "Y", "X")
    withdraw(api, "WX")

    ranked = asks(api)
    assert [ask["item_id"] for ask in ranked] == ["X", "E", "Z"]
    assert [ask["held"] for ask in ranked] == [1, 0, 0]
    assert [ask["cause"] == CAUSE for ask in ranked] == [True, False, True]
