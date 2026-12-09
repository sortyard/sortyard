"""Acceptance (sy-api-pickup-preview; owner intent I96, DESIGN section 6 view 2): the pickup
preview, getPickupPreview, shows what a project's lanes grant next and why each queued item
waits.

Each case is a user flow through the running system, on the shipped table: items are admitted
over the API (admitItem), the kernel service (`sortyard.services.kernel`, its observer paced by
the test) plans, queues and dispatches them, the real `sortyard-worker` runs every Job with a
scripted agent, a person withdraws an item (requestItemChange) and reads the preview
(GET /pickup-preview). GitHub and the cluster are the strict fakes (tests/runtime_harness.py), on
a lane (`walwarden`) of two slots.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Awaitable, Callable
from typing import Any

from tests.api_harness import WS, Response
from tests.pg import requires_postgres
from tests.runtime_harness import LANE as LANE_FILE
from tests.runtime_harness import Service, World, drive, world

pytestmark = requires_postgres

LANE = "walwarden"
#: A second lane, of one slot, on the same repository (CASE 2's grants across lanes).
HARBOR = "harbor"
HARBOR_FILE = LANE_FILE.replace(f'lane = "{LANE}"', f'lane = "{HARBOR}"').replace(
    "slots = 2", "slots = 1"
)
#: A third lane, of three slots (CASE 5: the slots a project holds in a lane shared with another).
DOCK = "dock"
DOCK_FILE = LANE_FILE.replace(f'lane = "{LANE}"', f'lane = "{DOCK}"').replace(
    "slots = 2", "slots = 3"
)


def preview(w: World, query: str = "project_id=proj-a", role: str = "viewer") -> Response:
    return w.api.ws("GET", f"/pickup-preview?{query}", role)


def shown(w: World, query: str = "project_id=proj-a") -> dict[str, Any]:
    reply = preview(w, query)
    assert reply.status == 200, reply.body
    return dict(reply.body)


def reasons(doc: dict[str, Any]) -> list[tuple[str, str, list[str]]]:
    return [(q["item_id"], q["reason"], q["blockers"]) for q in doc["queue"]]


def claims(doc: dict[str, Any]) -> list[str]:
    return [c["item_id"] for c in doc["next_claims"]]


def admit(w: World, item: str, *blocked_by: str, **more: Any) -> None:
    reply = w.admit(item, blocked_by=list(blocked_by), **more)
    assert reply.status == 201, reply.body


def withdraw(w: World, item: str) -> None:
    body = {"answer": "withdraw", "reason": "not wanted any more"}
    reply = w.api.ws("POST", f"/items/{item}/requests", "operator", body)
    assert reply.status == 202, reply.body


def slotted(w: World) -> list[str]:
    """The items holding a grant, in grant order."""
    with w.connect() as conn:
        rows = conn.execute(
            "SELECT item_id FROM sortyard.item_slot WHERE workspace_id = %s"
            " ORDER BY granted_at, item_id",
            (WS,),
        ).fetchall()
    return [row[0] for row in rows]


def records(w: World) -> dict[str, list[str]]:
    """Every row of the kernel's store, table by table."""
    with w.connect() as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'sortyard'"
                " AND table_type = 'BASE TABLE' ORDER BY 1"
            ).fetchall()
        ]
        return {
            table: sorted(
                json.dumps(row[0], sort_keys=True, default=str)
                for row in conn.execute(f"SELECT to_jsonb(t) FROM sortyard.{table} AS t")
            )
            for table in tables
        }


def run(scenario: Callable[[World, Service], Awaitable[None]], tmp_path: pathlib.Path) -> None:
    async def main() -> None:
        # The shipped table, a second lane and a third.
        async with world(
            tmp_path, adopted=None, more_lanes={HARBOR: HARBOR_FILE, DOCK: DOCK_FILE}
        ) as w:
            service = Service(w)
            try:
                await scenario(w, service)
            finally:
                await service.kill()

    asyncio.run(main())


def state(w: World, item: str) -> str | None:
    return w.states().get(item)


def queued(w: World, *items: str) -> Callable[[], bool]:
    """Every item in its queue state, holding no grant."""

    def done() -> bool:
        held = set(slotted(w))
        return all(state(w, item) == "admitted" and item not in held for item in items)

    return done


async def full_lane(w: World, service: Service) -> None:
    """S1 and S2 take the lane's two slots and stay in their builds."""
    w.held |= {"S1", "S2"}
    admit(w, "S1")
    admit(w, "S2")
    await drive(
        w,
        service,
        lambda: state(w, "S1") == "building" and state(w, "S2") == "building",
        "S1 and S2 building",
    )


async def full_lane_and_three_queued(w: World, service: Service) -> None:
    """CASE 1's lane: S1 and S2 hold its slots; D waits on W, which is withdrawn; A is ready,
    B waits on S1."""
    await full_lane(w, service)
    w.held |= {"W"}
    admit(w, "W")
    admit(w, "D", "W")
    await drive(w, service, queued(w, "W", "D"), "W and D queued")
    withdraw(w, "W")
    await drive(w, service, lambda: state(w, "W") == "withdrawn", "W withdrawn")
    admit(w, "A")
    admit(w, "B", "S1")
    await drive(w, service, queued(w, "A", "B", "D"), "A, B and D queued")


async def free_slots_and_several_ready(w: World, service: Service) -> None:
    """Both slots free and three items ready, Y ranked first (Z waits on it: held-first)."""
    await full_lane(w, service)
    admit(w, "X")
    admit(w, "Y")
    admit(w, "Z", "Y")
    await drive(w, service, queued(w, "X", "Y", "Z"), "X, Y and Z queued")
    assert reasons(shown(w)) == [
        ("X", "lane-full", []),
        ("Y", "lane-full", []),
        ("Z", "held-dependency", ["Y"]),
    ]
    withdraw(w, "S1")
    withdraw(w, "S2")
    await wait(w, lambda: state(w, "S1") == state(w, "S2") == "withdrawn", "S1, S2 withdrawn")


async def wait(w: World, done: Callable[[], bool], what: str) -> None:
    """Turns of the outside world, with no observer pass (nothing asks the scheduler)."""
    for _ in range(2000):
        if done():
            return
        await w.turn()
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}; states: {w.states()}")


def test_case_1_the_preview_gives_each_queued_item_its_reason_and_the_slot_holders(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario(w: World, service: Service) -> None:
        await full_lane_and_three_queued(w, service)
        doc = shown(w)
        assert doc["project_id"] == "proj-a"
        assert reasons(doc) == [
            ("D", "held-ended-blocker", ["W"]),
            ("A", "lane-full", []),
            ("B", "held-dependency", ["S1"]),
        ]
        assert [q["position"] for q in doc["queue"]] == [0, 1, 2]
        assert sorted((s["item_id"], s["lane"], s["state"]) for s in doc["slots"]) == [
            ("S1", LANE, "building"),
            ("S2", LANE, "building"),
        ]
        assert doc["lanes"] == [{"lane": LANE, "slots": 2, "free": 0, "held": 2}]
        assert doc["next_claims"] == []

        # E, admitted before F, is amended to wait on F: the preview keeps the project queue's
        # order (link order: F before E), as getProjectQueue gives it.
        admit(w, "E")
        admit(w, "F")
        await drive(w, service, queued(w, "E", "F"), "E and F queued")
        body = {"reason": "E needs F", "blocked_by": ["F"]}
        assert w.api.ws("POST", "/items/E/inputs", "operator", body).status == 200
        doc = shown(w)
        order = [q["item_id"] for q in doc["queue"]]
        queue = w.api.ws("GET", "/projects/proj-a/queue", "viewer")
        assert queue.status == 200, queue.body
        assert order == [q["id"] for q in queue.body["items"] if q["id"] in order]
        assert order.index("F") < order.index("E")
        assert ("E", "held-dependency", ["F"]) in reasons(doc)

    run(scenario, tmp_path)


def test_case_2_next_claims_are_the_order_the_scheduler_grants(tmp_path: pathlib.Path) -> None:
    async def scenario(w: World, service: Service) -> None:
        await free_slots_and_several_ready(w, service)
        doc = shown(w)
        assert reasons(doc) == [
            ("X", "eligible", []),
            ("Y", "eligible", []),
            ("Z", "held-dependency", ["Y"]),
        ]
        assert claims(doc) == ["Y", "X"]  # Y holds Z: held-first, then admission order
        assert doc["lanes"] == [{"lane": LANE, "slots": 2, "free": 2, "held": 0}]
        before = slotted(w)
        await drive(w, service, lambda: len(slotted(w)) == len(before) + 2, "two grants")
        assert slotted(w)[len(before) :] == claims(doc)

        # A slot is freed while A and A2 wait: both are eligible (a slot is free, so neither
        # is lane-full), A is the one claim, and is granted; then A2's lane is full.
        admit(w, "A")
        admit(w, "A2")
        await drive(w, service, queued(w, "A", "A2"), "A and A2 queued")
        assert ("A", "lane-full", []) in reasons(shown(w))
        withdraw(w, "X")
        await wait(w, lambda: state(w, "X") == "withdrawn", "X withdrawn")
        doc = shown(w)
        assert reasons(doc) == [  # link order: Z after Y, which holds a slot
            ("A", "eligible", []),
            ("A2", "eligible", []),
            ("Z", "held-dependency", ["Y"]),
        ]
        assert doc["lanes"] == [{"lane": LANE, "slots": 2, "free": 1, "held": 1}]
        assert claims(doc) == ["A"]
        await drive(w, service, lambda: "A" in slotted(w), "A granted")
        assert ("A2", "lane-full", []) in reasons(shown(w))

    run(scenario, tmp_path)


def test_case_2_next_claims_across_lanes_are_the_order_the_observer_gets_them_granted(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario(w: World, service: Service) -> None:
        # Both lanes full; then A1 and A2 queued on walwarden and B1, admitted after them, on
        # harbor; then every slot is freed.
        w.held |= {"H1"}
        admit(w, "H1", lane=HARBOR)
        await full_lane(w, service)
        await drive(w, service, lambda: state(w, "H1") == "building", "H1 building")
        admit(w, "A1")
        admit(w, "A2")
        admit(w, "B1", lane=HARBOR)
        await drive(w, service, queued(w, "A1", "A2", "B1"), "A1, A2 and B1 queued")
        for item in ("S1", "S2", "H1"):
            withdraw(w, item)
        await wait(
            w,
            lambda: state(w, "S1") == state(w, "S2") == state(w, "H1") == "withdrawn",
            "S1, S2 and H1 withdrawn",
        )
        doc = shown(w)
        assert doc["lanes"] == [
            {"lane": HARBOR, "slots": 1, "free": 1, "held": 0},
            {"lane": LANE, "slots": 2, "free": 2, "held": 0},
        ]
        # One pass asks in admission order: A1 is granted, then A2 (now first of its lane),
        # then B1.
        assert claims(doc) == ["A1", "A2", "B1"]
        assert [c["lane"] for c in doc["next_claims"]] == [LANE, LANE, HARBOR]
        assert claims(shown(w, f"project_id=proj-a&lane_id={HARBOR}")) == ["B1"]
        before = slotted(w)
        await drive(w, service, lambda: len(slotted(w)) == len(before) + 3, "three grants")
        assert slotted(w)[len(before) :] == claims(doc)

    run(scenario, tmp_path)


def test_case_3_claims_bounds_the_next_claims(tmp_path: pathlib.Path) -> None:
    async def scenario(w: World, service: Service) -> None:
        await free_slots_and_several_ready(w, service)
        assert claims(shown(w)) == ["Y", "X"]
        assert claims(shown(w, "project_id=proj-a&claims=1")) == ["Y"]
        assert claims(shown(w, "project_id=proj-a&claims=50")) == ["Y", "X"]
        for bad in ("0", "51", "-1", "ten", "1.5", ""):
            reply = preview(w, f"project_id=proj-a&claims={bad}")
            assert reply.status == 400, (bad, reply.status, reply.body)
        # Malformed or empty parameters are refused, never echoed nor taken as omitted.
        for query in ("project_id=bad%20id", "project_id=", "", "project_id=proj-a&lane_id="):
            reply = preview(w, query)
            assert reply.status == 400, (query, reply.status, reply.body)
        assert preview(w, "project_id=proj-a&lane_id=no-such-lane").status == 404

    run(scenario, tmp_path)


def test_case_4_another_projects_items_never_appear(tmp_path: pathlib.Path) -> None:
    async def scenario(w: World, service: Service) -> None:
        await full_lane(w, service)
        admit(w, "P")
        admit(w, "Q", project_id="proj-b")
        await drive(w, service, queued(w, "P", "Q"), "P and Q queued")
        doc = shown(w)
        assert [q["item_id"] for q in doc["queue"]] == ["P"]
        assert sorted(s["item_id"] for s in doc["slots"]) == ["S1", "S2"]
        other = shown(w, "project_id=proj-b")
        assert [q["item_id"] for q in other["queue"]] == ["Q"]
        assert other["slots"] == []

        # A token confined to proj-a is refused proj-b's preview as proj-b's queue refuses it.
        refused = preview(w, "project_id=proj-b", role="grooming-agent")
        queue = w.api.ws("GET", "/projects/proj-b/queue", "grooming-agent")
        assert queue.status == 403
        assert (refused.status, refused.body) == (queue.status, queue.body)
        assert preview(w, role="grooming-agent").status == 200

    run(scenario, tmp_path)


def test_case_5_the_preview_changes_nothing(tmp_path: pathlib.Path) -> None:
    async def scenario(w: World, service: Service) -> None:
        await full_lane_and_three_queued(w, service)
        withdraw(w, "S2")
        await wait(w, lambda: state(w, "S2") == "withdrawn", "S2 withdrawn")
        before = records(w)
        doc = shown(w)
        assert claims(doc) == ["A"]  # a slot is free, and the preview does not take it
        shown(w, "project_id=proj-a&claims=1")
        shown(w, f"project_id=proj-a&lane_id={LANE}")
        assert records(w) == before

    run(scenario, tmp_path)


def test_case_5_lanes_carry_the_slots_the_project_holds(tmp_path: pathlib.Path) -> None:
    async def scenario(w: World, service: Service) -> None:
        # On dock (three slots) proj-a's L1 and L2 and proj-b's M1 hold every slot; on walwarden
        # (two slots) proj-a's K1 holds one.
        w.held |= {"L1", "L2", "M1", "K1"}
        admit(w, "L1", lane=DOCK)
        admit(w, "L2", lane=DOCK)
        admit(w, "M1", lane=DOCK, project_id="proj-b")
        admit(w, "K1")
        await drive(
            w,
            service,
            lambda: all(state(w, i) == "building" for i in ("L1", "L2", "M1", "K1")),
            "L1, L2, M1 and K1 building",
        )
        doc = shown(w)
        assert doc["lanes"] == [
            {"lane": DOCK, "slots": 3, "free": 0, "held": 2},
            {"lane": LANE, "slots": 2, "free": 1, "held": 1},
        ]
        # Each lane's held is its count of the project's slot holders.
        for lane in doc["lanes"]:
            assert lane["held"] == sum(1 for s in doc["slots"] if s["lane"] == lane["lane"])
        # The other project sees its own holder only, and the same lane-wide free slots.
        assert shown(w, "project_id=proj-b")["lanes"] == [
            {"lane": DOCK, "slots": 3, "free": 0, "held": 1}
        ]
        assert shown(w, f"project_id=proj-a&lane_id={DOCK}")["lanes"] == [
            {"lane": DOCK, "slots": 3, "free": 0, "held": 2}
        ]

    run(scenario, tmp_path)


def test_a_project_id_with_a_trailing_newline_is_refused(tmp_path: pathlib.Path) -> None:
    """finding bff82608843c55d7: project_id is matched whole against the identifier pattern, so
    `proj-a` followed by a newline is refused (never answered for proj-a nor echoed back)."""

    async def scenario(w: World, service: Service) -> None:
        await full_lane_and_three_queued(w, service)
        for query in ("project_id=proj-a%0A", "project_id=proj-a%0A&claims=1"):
            reply = preview(w, query)
            assert reply.status == 400, (query, reply.status, reply.body)
            assert "proj-a\n" not in str(reply.body)
        doc = shown(w)
        assert doc["project_id"] == "proj-a"
        assert doc["queue"]

    run(scenario, tmp_path)
