"""Acceptance (sy-blocker-withdrawn-ask; SY-DEC-040 section 4 step 5): an item queued behind a
blocked_by item that ended withdrawn is asked about, instead of waiting for ever.

Each case is a user flow through the running system, on the shipped table (its planning stage
included): items are admitted over the API (admitItem, with the items they are blocked by), the
kernel service (`sortyard.services.kernel`, its observer paced by the test) plans, queues,
dispatches and merges them, the real `sortyard-worker` runs every Job with a scripted agent, and
a person withdraws an item (requestItemChange, answer `withdraw`), reads the project's open asks
(listProjectAsks), relinks an item (amendItem) or admits a replacement (admitItem `replaces`).
GitHub and the cluster are the strict fakes (tests/runtime_harness.py), on a lane with two
slots. The one clock the test moves is the ask's (`open_asks`' `now`), for its reroute.
"""

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from sortyard.kernel.asks import REROUTE, open_asks
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

pytestmark = requires_postgres

CAUSE = "blocker-withdrawn"
UNDECLARED = "service:metrics-api"  # a need the lane file does not declare: a person is asked


def asks(w: World) -> list[dict[str, Any]]:
    reply = w.api.ws("GET", "/projects/proj-a/asks", "viewer")
    assert reply.status == 200, reply.body
    return list(reply.body["asks"])


def withdraw(w: World, item: str) -> None:
    body = {"answer": "withdraw", "reason": "not wanted any more"}
    reply = w.api.ws("POST", f"/items/{item}/requests", "operator", body)
    assert reply.status == 202, reply.body


def admit(w: World, item: str, *blocked_by: str, **more: Any) -> None:
    reply = w.admit(item, blocked_by=list(blocked_by), **more)
    assert reply.status == 201, reply.body


def withdrawn_at(w: World, item: str) -> datetime:
    with w.connect() as conn:
        row = conn.execute(
            "SELECT entered_at FROM sortyard.item WHERE workspace_id = %s AND id = %s AND"
            " state = 'withdrawn'",
            (WS, item),
        ).fetchone()
    assert row is not None
    return row[0]  # type: ignore[no-any-return]


def run(scenario: Callable[[World, Service], Awaitable[None]], tmp_path: pathlib.Path) -> None:
    async def main() -> None:
        async with world(tmp_path, adopted=None) as w:  # the shipped table
            service = Service(w)
            try:
                await scenario(w, service)
            finally:
                await service.kill()

    asyncio.run(main())


async def until(w: World, service: Service, done: Callable[[], bool], what: str) -> None:
    await drive(w, service, done, what)


async def passes(w: World, service: Service, count: int = 3) -> None:
    for _ in range(count):
        await service.run_pass()
        await w.turn()


def state(w: World, item: str) -> str | None:
    return w.states().get(item)


def test_case_1_a_queued_item_behind_a_withdrawn_blocker_is_asked_about(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario(w: World, service: Service) -> None:
        w.held |= {"B"}  # B stays in its build until it is withdrawn
        admit(w, "B")
        admit(w, "A", "B")
        admit(w, "H", "A")  # waits on A: A's ask holds it
        await until(
            w,
            service,
            lambda: (
                state(w, "B") == "building"
                and state(w, "A") == "admitted"
                and state(w, "H") == "admitted"
            ),
            "B building, A and H queued",
        )
        assert asks(w) == []
        withdraw(w, "B")
        await until(w, service, lambda: state(w, "B") == "withdrawn", "B withdrawn")
        await passes(w, service)
        assert state(w, "A") == "admitted"

        (ask,) = asks(w)
        assert ask["item_id"] == "A"
        assert ask["cause"] == CAUSE
        assert ask["blockers"] == ["B"]
        assert ask["state"] == "admitted"
        assert ask["asked"] == ["operator"]
        assert (ask["held"], ask["held_ids"]) == (1, ["H"])
        assert ask["answers"] == []
        since = datetime.fromisoformat(ask["entered_at"])
        assert since == withdrawn_at(w, "B")

        # The same ask, unanswered past REROUTE: the admin is asked as well.
        with w.connect() as conn:
            (early,) = open_asks(conn, WS, "proj-a", since + REROUTE - timedelta(seconds=1))
            (late,) = open_asks(conn, WS, "proj-a", since + REROUTE + timedelta(seconds=1))
        assert (early["item_id"], early["asked"]) == ("A", ["operator"])
        assert (late["item_id"], late["cause"]) == ("A", CAUSE)
        assert late["asked"] == ["operator", "admin"]

    run(scenario, tmp_path)


def test_case_2_relinking_through_inputs_closes_the_ask_and_the_item_is_dispatched(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario(w: World, service: Service) -> None:
        w.held |= {"B"}
        admit(w, "M")
        admit(w, "B")
        admit(w, "A", "M", "B")
        await until(
            w,
            service,
            lambda: (
                state(w, "M") == "merged"
                and state(w, "B") == "building"
                and state(w, "A") == "admitted"
            ),
            "M merged, B building, A queued",
        )
        withdraw(w, "B")
        await until(w, service, lambda: state(w, "B") == "withdrawn", "B withdrawn")
        await passes(w, service)
        assert [ask["item_id"] for ask in asks(w)] == ["A"]
        assert state(w, "A") == "admitted"  # only a merge clears a link
        assert "A" not in [brief["item"] for brief in w.ran]

        body = {"reason": "B was withdrawn", "blocked_by": ["M"]}
        reply = w.api.ws("POST", "/items/A/inputs", "operator", body)
        assert reply.status == 200, reply.body
        assert asks(w) == []
        await until(w, service, lambda: state(w, "A") == "merged", "A dispatched and merged")
        moved = [to for to in w.path("A") if to is not None]  # the amendment moved nothing
        assert moved[:3] == ["planning", "admitted", "building"]

    run(scenario, tmp_path)


def test_case_3_admitting_a_replacement_moves_the_link_and_closes_the_ask(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario(w: World, service: Service) -> None:
        w.held |= {"B", "C"}
        admit(w, "B")
        admit(w, "A", "B")
        await until(
            w,
            service,
            lambda: state(w, "B") == "building" and state(w, "A") == "admitted",
            "B building, A queued",
        )
        withdraw(w, "B")
        await until(w, service, lambda: state(w, "B") == "withdrawn", "B withdrawn")
        await passes(w, service)
        assert [ask["item_id"] for ask in asks(w)] == ["A"]

        admit(w, "C", replaces="B")
        got = w.api.ws("GET", "/items/A", "viewer")
        assert got.status == 200, got.body
        assert got.body["blocked_by"] == ["C"]
        assert asks(w) == []
        await until(w, service, lambda: state(w, "C") == "building", "C building")
        await passes(w, service)
        assert state(w, "A") == "admitted"  # it waits on C, with no ask
        assert asks(w) == []

    run(scenario, tmp_path)


def test_case_4_withdrawing_the_item_closes_the_ask(tmp_path: pathlib.Path) -> None:
    async def scenario(w: World, service: Service) -> None:
        w.held |= {"B"}
        admit(w, "B")
        admit(w, "A", "B")
        await until(
            w,
            service,
            lambda: state(w, "B") == "building" and state(w, "A") == "admitted",
            "B building, A queued",
        )
        withdraw(w, "B")
        await until(w, service, lambda: state(w, "B") == "withdrawn", "B withdrawn")
        await passes(w, service)
        assert [ask["item_id"] for ask in asks(w)] == ["A"]
        withdraw(w, "A")
        await until(w, service, lambda: state(w, "A") == "withdrawn", "A withdrawn")
        assert asks(w) == []

    run(scenario, tmp_path)


def test_case_5_no_ask_for_merged_running_or_queued_blockers_nor_transitively(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario(w: World, service: Service) -> None:
        w.held |= {"R", "W"}
        admit(w, "M")
        admit(w, "R")
        admit(w, "Q", "R")  # queued behind R
        admit(w, "A", "M", "R", "Q")
        await until(
            w,
            service,
            lambda: (
                state(w, "M") == "merged"
                and state(w, "R") == "building"
                and state(w, "Q") == "admitted"
                and state(w, "A") == "admitted"
            ),
            "M merged, R building, Q and A queued",
        )
        await passes(w, service)
        assert asks(w) == []

        # A2 waits on B, B on W, which is withdrawn: B asks, A2 does not.
        admit(w, "W")
        admit(w, "B", "W")
        admit(w, "A2", "B")
        await until(
            w,
            service,
            lambda: (
                state(w, "W") == "building"
                and state(w, "B") == "admitted"
                and state(w, "A2") == "admitted"
            ),
            "W building, B and A2 queued",
        )
        withdraw(w, "W")
        await until(w, service, lambda: state(w, "W") == "withdrawn", "W withdrawn")
        await passes(w, service)
        (ask,) = asks(w)
        assert (ask["item_id"], ask["cause"], ask["blockers"]) == ("B", CAUSE, ["W"])
        assert (ask["held"], ask["held_ids"]) == (1, ["A2"])

    run(scenario, tmp_path)


def test_case_6_the_ranking_by_held_then_age_includes_the_new_asks(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario(w: World, service: Service) -> None:
        w.held |= {"ZB", "XB"}
        # Z asks first, holding nothing; its id sorts after E's.
        admit(w, "ZB")
        admit(w, "Z", "ZB")
        await until(
            w,
            service,
            lambda: state(w, "ZB") == "building" and state(w, "Z") == "admitted",
            "ZB building, Z queued",
        )
        withdraw(w, "ZB")
        await until(w, service, lambda: state(w, "ZB") == "withdrawn", "ZB withdrawn")
        await passes(w, service)
        # E asks later, holding nothing: its need is one the lane file does not declare, and
        # a person is asked about it.
        admit(w, "E", needs=[UNDECLARED])
        await until(w, service, lambda: state(w, "E") == "escalated", "E escalated")
        # X asks last, holding Y.
        admit(w, "XB")
        admit(w, "X", "XB")
        admit(w, "Y", "X")
        await until(
            w,
            service,
            lambda: (
                state(w, "XB") == "building"
                and state(w, "X") == "admitted"
                and state(w, "Y") == "admitted"
            ),
            "XB building, X and Y queued",
        )
        withdraw(w, "XB")
        await until(w, service, lambda: state(w, "XB") == "withdrawn", "XB withdrawn")
        await passes(w, service)

        ranked = asks(w)
        assert [ask["item_id"] for ask in ranked] == ["X", "Z", "E"]
        assert [ask["held"] for ask in ranked] == [1, 0, 0]
        assert [ask["cause"] == CAUSE for ask in ranked] == [True, True, False]
        opened = [datetime.fromisoformat(ask["entered_at"]) for ask in ranked]
        assert opened[1] < opened[2]  # Z, the older, before E

    run(scenario, tmp_path)
