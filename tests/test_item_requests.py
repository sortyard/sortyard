"""Acceptance (sy-asks-inbox; ROADMAP-2026-12-11, 'The asks inbox', first slice): listItemRequests
shows, for each answer sent to an item with requestItemChange, whether the item workflow took it
(delivered) and whether the item started a Job after it (picked up).

Over HTTP against the API service, with the item workflow on the test engine and a real Postgres,
driven as tests/test_decision_answers.py drives a request. Only the owners are scripted.

- CASE 1. A request the workflow took is listed with its id, answer, reason, by and sent_at (the
  audit entry's), and delivered {at, sequence, to} from the item's `request` Event.
- CASE 2. The next Job attempt recorded with JobTraces.started is its picked_up; one recorded
  before the delivery does not count.
- CASE 3. A request bound to a stay that ended before it arrived is delivered null, picked_up null.
- CASE 4. withdraw is delivered, with picked_up null.
- CASE 5. Two requests on one item are oldest first, each with its own delivery; another item's
  request is not listed.
- CASE 6. A viewer reads; a token confined to another project gets 403; no such item is 404.

sy-direction-no-silent-cut: a person's direction (the reason of an answer that carries one)
reaches the agent whole up to 8000 characters, through the real kernel, worker and briefs
(tests/runtime_harness); a longer one is refused with 422 naming the limit and the length
received, and the item is unchanged.
"""

from __future__ import annotations

import asyncio
import functools
import json
import pathlib
from collections.abc import Callable, Iterator
from typing import Any

import psycopg
import pytest

from sortyard.api import auth, handlers
from sortyard.engine import Registry
from sortyard.engine.testing import time_skipping_engine
from sortyard.kernel import policy as policies
from sortyard.kernel.item import register
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import shipped
from sortyard.lane.traces import JobTraces
from tests.api_harness import WS, Api, FakeSignals, FakeStarts, Response, role_binding, running_api
from tests.kernel_harness import Owners
from tests.old_tables import adopt_held
from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, world
from tests.test_decision_answers import (
    Running,
    admit_body,
    escalated_with,
    held,
    path_of,
    review,
    unresolved,
)
from tests.test_design_stage import (
    APPROVED,
    DESIGN,
    DESIGN_TABLE,
    REVISE,
    RISKY,
    _unagreed,
    each,
    said,
)
from tests.worker_harness import LANE

A, B, C = ("a" * 40, "b" * 40, "c" * 40)

# Escalated twice: once after the first fix round, and again after the build a restart sends it
# to (the second round of review and fix).
TWICE = {
    "checking": [
        {"outcome": "green", "detail": {"head": A}},
        {"outcome": "green", "detail": {"head": A}},
    ],
    "reviewing": [review(A, {"key": "naming", "text": "naming"})] * 2,
    "fixing": [unresolved(B, 0), unresolved(C, 0)],
}


def confined_viewer(api: Api, project: str) -> str:
    """A viewer's token confined to `project`."""
    api.insert(
        "operator",
        {
            "id": "op-b-viewer",
            "workspace_id": WS,
            "subject": "oidc|b-viewer",
            "display_name": "b-viewer",
            "state": "active",
        },
    )
    rb = role_binding("rb-b-viewer", "viewer", "op-b-viewer", "operator")
    rb["scope"] = {"kind": "project", "ref": project}
    api.insert("role_binding", rb)
    with api.db() as conn:
        return auth.issue_operator_token(conn, rb["id"], on_behalf_of="test-operator").token


def requests_of(api: Api, item: str, role: str = "viewer") -> Response:
    return api.ws("GET", f"/items/{item}/requests", role)


def request_events(api: Api, item: str) -> list[dict[str, Any]]:
    with psycopg.connect(api.conninfo) as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.event WHERE workspace_id = %s AND object_kind = 'item'"
            " AND object_id = %s AND transition = 'request' ORDER BY seq",
            (WS, item),
        ).fetchall()
    return [row[0] for row in rows]


def audit_of(api: Api, request_id: str) -> dict[str, Any]:
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'id' = %s",
            (request_id,),
        ).fetchone()
    assert row is not None
    return dict(row[0])


def job_started(api: Api, item: str, dispatch: int) -> tuple[Any, int]:
    """Record a Job attempt of `item` as the launcher does; its started_at and dispatch."""
    traces = JobTraces(functools.partial(psycopg.connect, api.conninfo))
    traces.started(WS, item, dispatch, 0, f"{item}-{dispatch}", {"mode": "build"})
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT started_at, dispatch FROM sortyard.trace_job"
            " WHERE workspace_id = %s AND item_id = %s AND dispatch = %s",
            (WS, item, dispatch),
        ).fetchone()
    assert row is not None
    return row[0], row[1]


def instant(value: Any) -> str:
    return str(value.isoformat()).replace("+00:00", "Z")


def same_instant(a: str, b: str) -> bool:
    from datetime import datetime

    return datetime.fromisoformat(a.replace("Z", "+00:00")) == datetime.fromisoformat(
        b.replace("Z", "+00:00")
    )


def scenario(body: Callable[[Api, Running, Callable[..., Any]], Any]) -> Any:
    owners = Owners(script={f"twice/{state}": list(r) for state, r in TWICE.items()})
    for state, replies in TWICE.items():
        owners.script[f"late/{state}"] = list(replies)

    async def run() -> Any:
        async with time_skipping_engine() as skipping:
            running = Running(asyncio.get_running_loop(), skipping.engine)
            held: list[tuple[str, str, Any]] = []
            holding: set[str] = set()

            def signal(workflow: str, name: str, payload: Any) -> None:
                if any(workflow.endswith(item) for item in holding):
                    held.append((workflow, name, payload))
                    return
                running.signal(workflow, name, payload)

            kernel = handlers.Kernel({LANE.name: LANE}, running.start, connect=running.connect)
            serving = running_api(signal_item=signal, kernel=kernel)
            api = await asyncio.to_thread(next, serving)
            running.conninfo = api.conninfo
            registry = Registry()
            by_owner = {s.owner: owners.owner for s in shipped().states.values() if s.owner}
            record = Ledger(functools.partial(psycopg.connect, api.conninfo)).record
            register(registry, owners=by_owner, decide=running.decide, record=record)
            worker = asyncio.create_task(skipping.engine.run_worker(registry))

            controls = {"held": held, "holding": holding}
            try:
                return await asyncio.to_thread(body, api, running, controls.__getitem__)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                await asyncio.to_thread(next, serving, None)

    return asyncio.run(run())


def poll(what: Callable[[], Any], accept: Callable[[Any], bool], name: str) -> Any:
    import time

    deadline = time.monotonic() + 60
    while True:
        value = what()
        if accept(value):
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {name}; last read: {value!r}")
        time.sleep(0.05)


def admit(api: Api, item: str) -> None:
    reply = api.ws("POST", "/items", "operator", admit_body(item))
    assert reply.status == 201, reply.body


def escalated(api: Api, item: str, times: int = 1) -> None:
    poll(
        lambda: path_of(api, item),
        lambda p: p[-1:] == ["escalated"] and p.count("escalated") == times,
        f"{item} escalated {times}",
    )


def answer(api: Api, item: str, answer: str) -> str:
    reply = api.ws(
        "POST", f"/items/{item}/requests", "operator",
        {"answer": answer, "reason": f"a person answers {answer}"},
    )  # fmt: skip
    assert reply.status == 202, reply.body
    request_id: str = reply.body["id"]
    return request_id


def delivered(api: Api, item: str, count: int) -> list[dict[str, Any]]:
    got: list[dict[str, Any]] = poll(
        lambda: requests_of(api, item).body["items"],
        lambda items: len(items) == count and all(r["delivered"] for r in items),
        f"{count} requests of {item} delivered",
    )
    return got


@requires_postgres
def test_the_requests_of_an_item_show_when_they_were_delivered_and_picked_up() -> None:
    def body(api: Api, running: Running, control: Callable[[str], Any]) -> None:
        held, holding = control("held"), control("holding")
        adopt_held(api)
        admit(api, "twice")
        escalated(api, "twice")
        # CASE 2: a Job attempt recorded before the answer is delivered does not count.
        job_started(api, "twice", 1)
        first = answer(api, "twice", "restart")
        (listed,) = delivered(api, "twice", 1)
        # CASE 1: the request as sent, and its delivery as the item's request Event has it.
        sent = audit_of(api, first)
        (event,) = [e for e in request_events(api, "twice") if e["facts"]["request"]["id"] == first]
        assert listed == {
            "id": first,
            "answer": "restart",
            "reason": "a person answers restart",
            "by": sent["actor"],
            "sent_at": sent["ts"],
            "delivered": {
                "at": event["ts"],
                "sequence": event["facts"]["sequence"],
                "to": event["transition"]["to"],
            },
            "picked_up": listed["picked_up"],
        }
        assert listed["by"]["kind"] == "operator"
        # CASE 2: the next Job attempt is its picked_up.
        started_at, dispatch = job_started(api, "twice", 2)
        (listed,) = requests_of(api, "twice").body["items"]
        assert listed["picked_up"] is not None
        assert same_instant(listed["picked_up"]["at"], instant(started_at))
        assert listed["picked_up"]["dispatch"] == dispatch == 2

        # CASE 4 and 5: the item escalates again, and withdraw ends it.
        escalated(api, "twice", 2)
        second = answer(api, "twice", "withdraw")
        both = delivered(api, "twice", 2)
        assert [r["id"] for r in both] == [first, second]  # oldest first
        assert both[0]["delivered"] == listed["delivered"]
        assert both[1]["delivered"]["sequence"] > both[0]["delivered"]["sequence"]
        assert both[1]["answer"] == "withdraw" and both[1]["picked_up"] is None

        # CASE 3: two answers checked against one question; the later one arrives first and
        # moves the item on, so the earlier one's stay has ended when it arrives.
        admit(api, "late")
        escalated(api, "late")
        holding.add("late")
        stale = answer(api, "late", "withdraw")
        taken = answer(api, "late", "restart")
        holding.clear()
        (late_first, late_second) = held
        running.signal(*late_second)
        poll(lambda: request_events(api, "late"), lambda e: len(e) == 1, "late taken")
        running.signal(*late_first)
        # The item escalates again; a third answer is taken after the stale one was seen.
        escalated(api, "late", 2)
        third = answer(api, "late", "withdraw")
        poll(lambda: path_of(api, "late"), lambda p: p[-1:] == ["withdrawn"], "late withdrawn")
        listed_late = requests_of(api, "late").body["items"]
        assert [r["id"] for r in listed_late] == [stale, taken, third]
        assert listed_late[0]["delivered"] is None and listed_late[0]["picked_up"] is None
        assert listed_late[1]["delivered"] is not None
        assert listed_late[2]["delivered"] is not None
        assert [e["facts"]["request"]["id"] for e in request_events(api, "late")] == [taken, third]
        # CASE 5: a request on another item is not listed.
        assert {r["id"] for r in requests_of(api, "twice").body["items"]} == {first, second}

        # CASE 6: who may read.
        assert requests_of(api, "twice", "viewer").status == 200
        other = confined_viewer(api, "proj-b")
        refused = api.call("GET", f"/v1/workspaces/{WS}/items/twice/requests", token=other)
        assert refused.status == 403, refused.body
        assert requests_of(api, "no-such-item").status == 404

    scenario(body)


# --- sy-direction-no-silent-cut: a person's direction reaches the agent whole, or is refused ------

#: A long direction, four points, 3000 characters: past the 1000 it was cut at before.
LONG = (
    "1. Keep the rule in env.py alone. 2. job.py only calls it. 3. Name the Secret by label. "
    "4. Leave the widget's reset as it is. "
)
LONG = (LONG * (3000 // len(LONG) + 1))[:2991] + " THE END."
assert len(LONG) == 3000 and LONG.endswith("THE END.")


@pytest.fixture
def held_api() -> Iterator[Api]:
    """The API service, its item workflows faked: items are set in place (`held`)."""
    signals = FakeSignals(set())
    holder: dict[str, str] = {}
    kernel = handlers.Kernel(
        {LANE.name: LANE}, FakeStarts(), connect=lambda: psycopg.connect(holder["conninfo"])
    )
    serving = running_api(signal_item=signals, kernel=kernel)
    made = next(serving)
    holder["conninfo"] = made.conninfo
    yield made
    next(serving, None)


@requires_postgres
@pytest.mark.parametrize("over", [policies.DIRECTION_LIMIT + 1, 9000])
def test_a_direction_over_the_limit_is_refused_422_and_the_item_is_unchanged(
    held_api: Api, over: int
) -> None:
    api = held_api
    """CASE 3: a reason over 8000 characters on an answer that carries a direction is refused
    with 422 naming the limit and the length received; nothing is sent or recorded."""
    item = f"long-{over}"
    held(api, item, "escalated", escalated_with("outcome", "stuck"))
    before = api.ws("GET", f"/items/{item}", "viewer").body
    reason = "x" * over
    for answer_ in ("direct", "continue"):
        reply = api.ws("POST", f"/items/{item}/requests", "operator",
                       {"answer": answer_, "reason": reason})  # fmt: skip
        assert reply.status == 422, reply.body
        assert "8000" in reply.body["detail"] and str(over) in reply.body["detail"]
    # A blank reason over the limit is told the limit and its length too, not a generic 422.
    blank = api.ws("POST", f"/items/{item}/requests", "operator",
                   {"answer": "direct", "reason": " " * over})  # fmt: skip
    assert blank.status == 422, blank.body
    assert "8000" in blank.body["detail"] and str(over) in blank.body["detail"], blank.body
    assert api.signals is not None and api.signals.sent == []
    assert api.ws("GET", f"/items/{item}", "viewer").body == before
    assert requests_of(api, item).body["items"] == []
    # CASE 3 and 4: at the limit, and a short reason, are taken as before.
    ok = api.ws("POST", f"/items/{item}/requests", "operator",
                {"answer": "direct", "reason": "y" * policies.DIRECTION_LIMIT})  # fmt: skip
    assert ok.status == 202, ok.body
    assert api.signals.sent[-1][1]["request"]["reason"] == "y" * policies.DIRECTION_LIMIT


@requires_postgres
def test_a_long_direct_answer_reaches_the_next_designers_brief_whole(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1: a direct answer with a 3000-character reason: the next dispatch's brief contains
    the reason byte for byte (quoted as data)."""

    async def scenario() -> None:
        actions = {
            "design": each({"design": DESIGN}, {"design": DESIGN}, {"design": DESIGN}),
            "design-review": each(REVISE, REVISE, APPROVED),
        }
        async with world(tmp_path, adopted=DESIGN_TABLE, actions=actions) as w:
            service = Service(w)
            try:
                await _unagreed(w, service, "LONG-1")
                sent = {"answer": "direct", "reason": LONG}
                reply = w.api.ws("POST", "/items/LONG-1/requests", "operator", sent)
                assert reply.status == 202, reply.body
                await drive(w, service, lambda: len(w.ran) >= 5, "the directed design")
            finally:
                await service.kill()
            directed = w.ran[4]
            assert directed["mode"] == "design"
            assert LONG in directed["text"] and json.dumps(LONG) in directed["text"]

    asyncio.run(scenario())


@requires_postgres
def test_a_long_continue_on_needs_direction_reaches_the_designer_whole(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2: continue on a needs-direction question with a 3000-character reason: the reason
    reaches the designer whole."""

    async def scenario() -> None:
        actions = {
            "design": each({"needs-direction": "which App?"}, {"design": DESIGN}),
            "design-review": said(APPROVED),
        }
        async with world(tmp_path, adopted=DESIGN_TABLE, actions=actions) as w:
            service = Service(w)
            try:
                assert w.admit("LONG-2", spec=RISKY).status == 201
                await drive(w, service, lambda: w.states().get("LONG-2") == "escalated", "asked")
                sent = {"answer": "continue", "reason": LONG}
                reply = w.api.ws("POST", "/items/LONG-2/requests", "operator", sent)
                assert reply.status == 202, reply.body
                await drive(w, service, lambda: len(w.ran) >= 2, "the second design")
            finally:
                await service.kill()
            again = w.ran[1]
            assert again["mode"] == "design"
            assert "A person's direction for this design (continue)" in again["text"]
            assert LONG in again["text"]

    asyncio.run(scenario())
