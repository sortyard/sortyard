"""Acceptance (SY-DEC-040 first slice entry 3, sy-definitions-pinning): admission resolves the
item's project's state table and decision policy from the registry and the item keeps them.

- Equal before replacing: an item admitted with nothing adopted starts on exactly the record it
  started on before the registry (the shipped table's, through a lane's check-limit too), and
  so does one admitted under an adopted copy of the shipped file. The item workflow is a pure
  function of its start record and its inputs, so the same record is the same behaviour.
- Two projects of one workspace, one with checking at 30 minutes: an item admitted to each runs
  under its own, and each timeline names the definition scope and version.
- Adopting a new version changes the next admitted item only; the item in flight keeps its
  table (it travels in its workflow from the start, so a worker restart cannot change it).
- A lane's check-limit still applies on top.
- An item blocked by an item of another project is released when that item reaches the merged
  state of its own table.
- The decision step answers from the policy the item pinned, else the deployment's.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from psycopg.types.json import Jsonb

from sortyard import definitions as d
from sortyard.api import handlers
from sortyard.kernel import policy, states
from sortyard.kernel.admission import Admission, Pinned, admit
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.scheduler import Scheduler
from sortyard.lane.runtime import build
from tests.api_harness import WS, Api, FakeStarts, project, running_api
from tests.kernel_db import PROJECTS, SPEC, Connect, database, enter
from tests.pg import requires_postgres
from tests.worker_harness import LANE

TABLE = states.shipped_text()
THIRTY = TABLE.replace('limit = "10m"', 'limit = "30m"', 1)
SLOW_LANE = replace(LANE, name="slowlane", check_limit=timedelta(minutes=150))


def body(item: str, project: str = "proj-a", lane: str = LANE.name) -> dict[str, Any]:
    return {
        "id": item,
        "project_id": project,
        "title": item,
        "lane": lane,
        "repository": "walwarden/app",
        "spec": SPEC,
    }


@pytest.fixture
def starts() -> FakeStarts:
    return FakeStarts()


@pytest.fixture
def api(starts: FakeStarts) -> Iterator[Api]:
    kernel = handlers.Kernel({LANE.name: LANE, SLOW_LANE.name: SLOW_LANE}, starts)
    yield from running_api(kernel=kernel)


def checking(starts: FakeStarts, item: str) -> timedelta | None:
    limit = starts.tables[item].states["checking"].limit
    assert limit is not None
    return limit.duration


def admit_ok(api: Api, item: str, **over: Any) -> None:
    reply = api.ws("POST", "/items", "operator", body(item, **over))
    assert reply.status == 201, reply.body


def adopt(api: Api, text: str, project: str | None = None, kind: str = "state-table") -> int:
    asked: dict[str, Any] = {"text": text, **({"project_id": project} if project else {})}
    reply = api.ws("POST", f"/definitions/{kind}/versions", "operator", asked)
    assert reply.status == 201, reply.body
    return int(reply.body["version"])


def test_a_stored_record_round_trips_to_the_record_items_start_on_today() -> None:
    shipped = states.to_record(states.shipped())
    assert d.default(d.STATE_TABLE).record == shipped
    assert states.to_record(d.table_of(d.default(d.STATE_TABLE))) == shipped
    _, checked = d.check(d.STATE_TABLE, TABLE)
    assert checked is not None and states.to_record(states.from_record(checked)) == shipped
    lane = states.with_checking_limit(states.shipped(), timedelta(minutes=150))
    from_db = states.with_checking_limit(
        d.table_of(d.default(d.STATE_TABLE)), timedelta(minutes=150)
    )
    assert states.to_record(from_db) == states.to_record(lane)


@requires_postgres
def test_an_item_on_the_default_starts_on_the_record_it_started_on_before(
    api: Api, starts: FakeStarts
) -> None:
    shipped = states.to_record(states.shipped())
    admit_ok(api, "ITEM-1")
    assert states.to_record(starts.tables["ITEM-1"]) == shipped
    admit_ok(api, "ITEM-2", lane="slowlane")
    before = states.to_record(states.with_checking_limit(states.shipped(), timedelta(minutes=150)))
    assert states.to_record(starts.tables["ITEM-2"]) == before
    # An adopted copy of the shipped file is the same record again.
    adopt(api, TABLE)
    admit_ok(api, "ITEM-3")
    assert states.to_record(starts.tables["ITEM-3"]) == shipped
    timeline = api.ws("GET", "/items/ITEM-1/timeline", "viewer").body
    assert timeline["definitions"]["state-table"] == {
        "kind": "state-table",
        "scope": "default",
        "project_id": None,
        "version": None,
    }


@requires_postgres
def test_two_projects_each_run_under_their_own_table(api: Api, starts: FakeStarts) -> None:
    adopt(api, THIRTY, project="proj-a")
    admit_ok(api, "ITEM-A")
    admit_ok(api, "ITEM-B", project="proj-b")
    assert checking(starts, "ITEM-A") == timedelta(minutes=30)
    assert checking(starts, "ITEM-B") == timedelta(minutes=10)
    a = api.ws("GET", "/items/ITEM-A/timeline", "viewer").body["definitions"]
    b = api.ws("GET", "/items/ITEM-B", "viewer").body["definitions"]
    assert a["state-table"] == {
        "kind": "state-table",
        "scope": "project",
        "project_id": "proj-a",
        "version": 1,
    }
    assert b["state-table"]["scope"] == "default"
    assert a["decision-policy"]["scope"] == "default"


@requires_postgres
def test_a_new_version_reaches_the_next_item_only(api: Api, starts: FakeStarts) -> None:
    adopt(api, THIRTY, project="proj-a")
    admit_ok(api, "ITEM-1")
    first = states.to_record(starts.tables["ITEM-1"])
    assert adopt(api, TABLE.replace('limit = "10m"', 'limit = "45m"', 1), project="proj-a") == 2
    admit_ok(api, "ITEM-2")
    assert checking(starts, "ITEM-2") == timedelta(minutes=45)
    # The item in flight keeps what it started on, and says so.
    assert states.to_record(starts.tables["ITEM-1"]) == first
    pinned = api.ws("GET", "/items/ITEM-1", "viewer").body["definitions"]["state-table"]
    assert pinned["version"] == 1


@requires_postgres
def test_a_lanes_check_limit_still_applies_on_top(api: Api, starts: FakeStarts) -> None:
    adopt(api, THIRTY, project="proj-a")
    admit_ok(api, "ITEM-1", lane="slowlane")
    assert checking(starts, "ITEM-1") == timedelta(minutes=150)


# --- the blocker's own merged state ----------------------------------------------------------

LANDED = TABLE.replace("[states.merged]", "[states.landed]").replace(
    'merged = "merged"', 'merged = "landed"'
)


@pytest.fixture
def connect() -> Iterator[Connect]:
    yield from database()


def record(connect: Connect, item: str, state: str, table: states.StateTable) -> None:
    declared = table.state(state)
    with connect() as conn:
        row = conn.execute(
            "SELECT sequence, state, state_kind FROM sortyard.item WHERE workspace_id = %s"
            " AND id = %s",
            (WS, item),
        ).fetchone()
    assert row is not None
    Ledger(connect).record(
        {
            "item": item,
            "tenant": WS,
            "sequence": row[0] + 1,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": datetime.now(UTC).isoformat(),
            "from_state": row[1],
            "from_kind": row[2],
            "cause": "outcome",
            "dispatch": row[0] + 1,
            "attempt": 1,
            "action": None,
            "detail": {},
            "deadline": None,
        }
    )


@requires_postgres
def test_a_blocker_is_merged_in_its_own_tables_merged_state(connect: Connect) -> None:
    errors, checked = d.check(d.STATE_TABLE, LANDED)
    assert errors == [] and checked is not None
    landed = states.from_record(checked)
    assert states.merged_states(landed) == ["landed"]
    with connect() as conn:
        other = {**project("proj-c"), "workspace_id": WS}
        conn.execute("INSERT INTO sortyard.project (doc) VALUES (%s)", [Jsonb(other)])
    lanes = {LANE.name: replace(LANE, slots=2)}
    for item, home, table, blocked in (
        ("A", PROJECTS[WS], landed, ()),
        ("B", "proj-c", states.shipped(), ("A",)),
    ):
        asked = Admission(
            tenant=WS,
            item=item,
            project=home,
            title=item,
            lane=LANE.name,
            repository="walwarden/app",
            spec=SPEC,
            blocked_by=blocked,
        )
        pinned = Pinned({}, tuple(states.merged_states(table)))
        with connect() as conn:
            assert admit(conn, lanes, asked, table, pinned)
        enter(connect, item, "admitted")
    scheduler = Scheduler(connect, lanes)

    def dispatched(item: str) -> bool:
        call = {"tenant": WS, "item": item, "state": "admitted", "dispatch": 1}
        return scheduler(call) is not None

    assert dispatched("A") and not dispatched("B")
    record(connect, "A", "landed", landed)  # its table's merged state, not one named merged
    assert dispatched("B")


# --- the decision step ------------------------------------------------------------------------


@requires_postgres
def test_the_decision_step_answers_from_the_pinned_policy(connect: Connect) -> None:
    answer_wait = (
        'version = 1\n[[rules]]\ncause = "limit"\nanswer = "wait"\nreverse = "Ask again."\n'
    )
    _, rules = d.check(d.DECISION_POLICY, answer_wait)
    assert rules is not None
    lanes = {LANE.name: LANE}
    for item, pinned_rules in (("P", rules), ("D", None)):
        asked = Admission(
            tenant=WS,
            item=item,
            project=PROJECTS[WS],
            title=item,
            lane=LANE.name,
            repository="walwarden/app",
            spec=SPEC,
        )
        with connect() as conn:
            admit(conn, lanes, asked, None, Pinned({}, ("merged",), pinned_rules))
    built = build(
        connect=connect,
        lanes=lanes,
        github=MagicMock(),
        jobs=MagicMock(),
        config=MagicMock(),
        probes={"runner-pool": MagicMock()},
        choose=MagicMock(),
        policy=policy.shipped(),
    )
    question = {"tenant": WS, "state": "checking", "cause": "limit", "action": "rerun-checks"}
    assert built.decide({**question, "item": "P"}) == {"answer": "wait", "reverse": "Ask again."}
    assert built.decide({**question, "item": "D"}) is None  # the shipped policy has no such rule
