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
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from sortyard.engine import Engine
from sortyard.kernel.scheduler import Scheduler
from sortyard.lane.jobs import ITEM_LABEL
from sortyard.lane.worker import item_label
from sortyard.services import kernel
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


def jobs_of(w: World, item: str) -> list[str]:
    """The item's Jobs the cluster still holds."""
    label = item_label(WS, item)
    return [
        name
        for name in w.cluster.names("job")
        if w.cluster.get("job", name)["metadata"]["labels"].get(ITEM_LABEL) == label
    ]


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
        # And its end done: its Job released (a Job whose pod never started is audited as it
        # is deleted), so nothing of S2's own is still being written as the preview is read.
        await wait(w, lambda: not jobs_of(w, "S2"), "S2's Jobs released")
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


async def next_pass(w: World) -> list[str]:
    """One pass of the kernel service's own observer (as `serve` builds it), with no worker
    running: the slots that pass granted, in grant order."""
    settings = w.settings()
    engine = await Engine.connect(settings.engine_target, namespace=settings.engine_namespace)
    observer = kernel.assemble(settings).observer(engine)
    before = slotted(w)
    await observer.run_pass()
    return slotted(w)[len(before) :]


async def service_pass(w: World, service: Service) -> list[str]:
    """The running service's next observer pass: the slots it granted, in grant order."""
    before = slotted(w)
    await service.run_pass()
    return slotted(w)[len(before) :]


def test_finding_an_item_with_no_open_stay_asks_nothing_as_the_observer_does(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario(w: World, service: Service) -> None:
        # Both lanes full; A2 queued on walwarden and B, admitted after it, on harbor; then
        # every slot is freed. Nothing after this needs a Job run.
        w.held |= {"H1", "A2", "B", "X", "Z"}
        admit(w, "H1", lane=HARBOR)
        await full_lane(w, service)
        await drive(w, service, lambda: state(w, "H1") == "building", "H1 building")
        admit(w, "A2")
        admit(w, "B", lane=HARBOR)
        await drive(w, service, queued(w, "A2", "B"), "A2 and B queued")
        for item in ("S1", "S2", "H1"):
            withdraw(w, item)
        await wait(
            w,
            lambda: state(w, "S1") == state(w, "S2") == state(w, "H1") == "withdrawn",
            "S1, S2 and H1 withdrawn",
        )
        await service.kill()

        # X is admitted with nothing running its workflow: it has no state, so no open stay.
        # Z waits on X, so X ranks first on walwarden (held-first), before A2.
        admit(w, "X")
        admit(w, "Z", "X")
        assert state(w, "X") is None
        doc = shown(w)
        assert {(q["item_id"], q["lane"]) for q in doc["queue"]} >= {("X", LANE), ("A2", LANE)}
        # CASE 1: A2 waits behind X, which asks nothing yet; B is granted.
        assert claims(doc) == ["B"]
        # CASE 3: the observer's next pass grants just that, and nothing after it.
        assert await next_pass(w) == claims(doc)
        assert claims(shown(w)) == []
        assert await next_pass(w) == []

    run(scenario, tmp_path)


def asked(
    monkeypatch: pytest.MonkeyPatch, w: World, slow: str, failing: str, holders: tuple[str, ...]
) -> tuple[list[str], threading.Event]:
    """The items whose scheduler call has returned without raising, each once per call (the
    kernel service runs in this process, its scheduler on the engine's step threads).

    The workflow records an item's queue state, then asks the scheduler in a separate activity,
    so an item can read `admitted` with no slot while its ask is still to come. Two test-only
    faults, as a busy runner can cause, make that ask land after the slots are freed unless the
    test waits for it: `slow`'s first ask is held until every one of `holders` is withdrawn (at
    most a few seconds), and `failing`'s first ask raises, so the engine retries it, and that
    retry is held until the test has read the preview (the returned event; at most a few
    seconds). An ask that lands after the slots are freed grants the item, ahead of the preview
    or of the observer pass the test compares it with. The test waits for the asks themselves,
    not for the state, and an ask that raised is not one: its retry is still to come."""
    call = Scheduler.__call__
    done: list[str] = []
    asks: dict[str, int] = {}
    lock = threading.Lock()
    read = threading.Event()

    def hold(until: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not until():
            time.sleep(0.05)

    def slowed(self: Scheduler, payload: Any) -> Any:
        item = str(payload["item"])
        with lock:
            asks[item] = asks.get(item, 0) + 1
            n = asks[item]
        if item == failing and n == 1:
            raise RuntimeError(f"test fault: {item}'s first scheduler ask fails")
        if item == slow and n == 1:
            hold(lambda: all(state(w, holder) == "withdrawn" for holder in holders))
        if item == failing and n == 2:
            hold(read.is_set)
        # Only an ask that returns counts: one that raises is retried by the workflow engine,
        # and that retry, still to come, could grant once the slots are freed.
        result = call(self, payload)
        with lock:
            done.append(item)
        return result

    monkeypatch.setattr(Scheduler, "__call__", slowed)
    return done, read


def test_finding_once_its_stay_is_open_the_item_asks_first_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holders = ("S1", "S2", "H1")

    async def scenario(w: World, service: Service) -> None:
        done, read = asked(monkeypatch, w, slow="X", failing="B", holders=holders)
        # Both lanes full: S1 and S2 hold walwarden, H1 harbor.
        w.held |= {"H1", "X", "Z", "A2", "B"}
        admit(w, "H1", lane=HARBOR)
        await full_lane(w, service)
        await drive(w, service, lambda: state(w, "H1") == "building", "H1 building")
        # X, Z (waiting on X), A2 and B are admitted and record their open stays while every
        # slot is held, so the scheduler, which each asks after it records, grants none of them.
        # The test waits for those asks to have returned, not only for the recorded state: an
        # ask still to come when the slots are freed would grant ahead of the preview.
        waiting = ("X", "Z", "A2", "B")
        admit(w, "X")
        admit(w, "Z", "X")
        admit(w, "A2")
        admit(w, "B", lane=HARBOR)
        await wait(
            w,
            lambda: queued(w, *waiting)() and set(waiting) <= set(done),
            "X, Z, A2 and B in their open stays, each having asked the scheduler",
        )
        # The slots are freed with no observer pass: nothing asks the scheduler meanwhile.
        for item in ("S1", "S2", "H1"):
            withdraw(w, item)
        await wait(
            w,
            lambda: state(w, "S1") == state(w, "S2") == state(w, "H1") == "withdrawn",
            "S1, S2 and H1 withdrawn",
        )
        assert not set(slotted(w)) & set(waiting)
        doc = shown(w)
        read.set()
        # CASE 2: X, with its open stay, is granted first on walwarden (held-first), then A2;
        # B on harbor.
        assert claims(doc) == ["X", "A2", "B"]
        # CASE 3: the service's next observer pass grants in that order.
        assert await service_pass(w, service) == claims(doc)

    run(scenario, tmp_path)


def test_finding_a_window_ending_while_the_preview_reads_never_shows_a_slot_both_held_and_free(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1 and S2 hold the lane's two slots, S1 under a window that ends while the preview is
    being read (between its read of the holders and its read of the lane's free slots). The
    reply reads every window at its computed_at: S1 is a holder and its slot is not free, so
    the lane shows two held and none free, never two held and one free."""
    from sortyard.api import handlers
    from sortyard.kernel.store import open_stay_keys

    async def scenario(w: World, service: Service) -> None:
        await full_lane(w, service)
        with w.connect() as conn:
            row = conn.execute(
                "UPDATE sortyard.item_slot SET release_at = clock_timestamp() + interval '0.5 s'"
                " WHERE workspace_id = %s AND item_id = 'S1' RETURNING release_at",
                (WS,),
            ).fetchone()
        assert row is not None
        ends = row[0]
        stays = open_stay_keys

        def slow(*args: Any, **kwargs: Any) -> Any:  # the window ends between the reads
            time.sleep(1.0)
            return stays(*args, **kwargs)

        monkeypatch.setattr(handlers, "open_stay_keys", slow)
        doc = shown(w)
        monkeypatch.setattr(handlers, "open_stay_keys", stays)
        from datetime import datetime

        assert datetime.fromisoformat(doc["computed_at"]) < ends  # read before it ended
        assert doc["lanes"] == [{"lane": LANE, "slots": 2, "free": 0, "held": 2}]

    run(scenario, tmp_path)
