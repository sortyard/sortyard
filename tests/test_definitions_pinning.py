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

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard import definitions as d
from sortyard import layers
from sortyard.api import handlers, store
from sortyard.kernel import policy, states
from sortyard.kernel.admission import Admission, Pinned, admit
from sortyard.kernel.item import rules_of
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.scheduler import Scheduler
from sortyard.lane.runtime import build
from tests.api_harness import WS, Api, FakeStarts, project, running_api
from tests.kernel_db import PROJECTS, SPEC, Connect, database, enter
from tests.pg import requires_postgres
from tests.worker_harness import LANE

TABLE = states.shipped_text()
THIRTY = TABLE.replace('probe = true\nlimit = "10m"', 'probe = true\nlimit = "30m"', 1)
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
    assert (
        adopt(
            api,
            TABLE.replace('probe = true\nlimit = "10m"', 'probe = true\nlimit = "45m"', 1),
            project="proj-a",
        )
        == 2
    )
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
    # The registry refuses such a table for now (a rollback to a release before pinning would
    # not know `landed`); the kernel's own reading of a blocker's merged states is shown here.
    errors, _ = d.check(d.STATE_TABLE, LANDED)
    assert any("'landed'" in error for error in errors), errors
    landed = states.load(LANDED)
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


# --- retries and what an item keeps -----------------------------------------------------------


class LosingStarts(FakeStarts):
    """The engine takes the first start and its answer is lost: the API sees a timeout."""

    def __init__(self) -> None:
        super().__init__()
        self.lost = True

    def __call__(self, tenant: str, item: str, risk_tier: str, table: states.StateTable) -> None:
        super().__call__(tenant, item, risk_tier, table)
        if self.lost:
            self.lost = False
            raise TimeoutError("the answer was lost")


@pytest.fixture
def pinning_api() -> Iterator[tuple[Api, LosingStarts]]:
    starts = LosingStarts()
    where: dict[str, str] = {}

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(where["dsn"], autocommit=True)

    kernel = handlers.Kernel(
        {LANE.name: LANE}, starts, connect, lambda: dict(starts.markers), starts.started_with
    )
    for api in running_api(kernel=kernel):
        where["dsn"] = api.conninfo
        yield api, starts


@pytest.fixture
def unreadable() -> Iterator[tuple[Api, LosingStarts, handlers.Kernel]]:
    """The API keeping pins, on an engine whose starts it cannot read back (`Kernel.started`
    None)."""
    starts = LosingStarts()
    where: dict[str, str] = {}

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(where["dsn"], autocommit=True)

    kernel = handlers.Kernel({LANE.name: LANE}, starts, connect, lambda: dict(starts.markers))
    for api in running_api(kernel=kernel):
        where["dsn"] = api.conninfo
        yield api, starts, kernel


@requires_postgres
def test_a_legacy_winner_an_unreadable_engine_refuses_twice_is_never_admitted_on_a_guess(
    unreadable: tuple[Api, LosingStarts, handlers.Kernel],
) -> None:
    """A legacy start (shipped table, merge gate off) lands first; this installation starts
    with the merge gate on and cannot read the engine's starts back. Its own start is refused as
    a duplicate and that reply is lost; the identical retry's start is refused as a duplicate
    too. Neither is taken as recovery: nothing is admitted on the tentative table or the
    installation's markers, and the pin is not corrected to a guess. Once the engine can be read
    back, the same request admits as the winning run has it."""
    api, starts, kernel = unreadable
    adopt(api, THIRTY, project="proj-a")  # a new start would run on a table of its own
    legacy = states.shipped()
    starts.started.append((WS, "ITEM-1", "medium"))
    starts.tables["ITEM-1"] = legacy
    starts.marked["ITEM-1"] = {"merge_gate": False}
    starts.markers["merge_gate"] = True
    starts.lost = False
    real = starts.__call__

    def duplicate_reply_lost(tenant: str, item: str, risk: str, table: states.StateTable) -> None:
        try:
            real(tenant, item, risk, table)
        except ValueError:
            raise TimeoutError("the duplicate's reply was lost") from None

    object.__setattr__(kernel, "start_item", duplicate_reply_lost)
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    object.__setattr__(kernel, "start_item", starts)
    tentative = kept_pin(api, "ITEM-1")
    again = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert again.status == 409, again.body
    assert again.body["reason_code"] == "unreadable_start"
    assert api.ws("GET", "/items/ITEM-1", "viewer").status == 404  # nothing committed
    assert kept_pin(api, "ITEM-1") == tentative  # no correction to a guess
    assert [s[1] for s in starts.started] == ["ITEM-1"]
    assert states.to_record(starts.tables["ITEM-1"]) == states.to_record(legacy)
    # The engine read back: the identical retry admits the winner's table and markers.
    object.__setattr__(kernel, "started", starts.started_with)
    admitted = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert admitted.status == 201, admitted.body
    record, refs = kept_pin(api, "ITEM-1")
    assert record == states.to_record(legacy)
    assert refs["state-table"]["scope"] == "default"
    with api.db() as conn:
        row = conn.execute(
            "SELECT markers FROM sortyard.item_pin WHERE item_id = 'ITEM-1'"
        ).fetchone()
    assert row is not None and row[0] == {"merge_gate": False}


@requires_postgres
def test_a_duplicate_an_unreadable_engine_refuses_on_a_first_attempt_writes_nothing(
    unreadable: tuple[Api, LosingStarts, handlers.Kernel],
) -> None:
    """The first attempt's start refused as a duplicate (a legacy start landed first), the
    engine unreadable: no item is built from the image's defaults and today's markers."""
    api, starts, _ = unreadable
    starts.started.append((WS, "ITEM-1", "medium"))
    starts.tables["ITEM-1"] = states.shipped()
    starts.marked["ITEM-1"] = {"merge_gate": False}
    starts.markers["merge_gate"] = True
    refused = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert refused.status == 409, refused.body
    assert refused.body["reason_code"] == "unreadable_start"
    assert api.ws("GET", "/items/ITEM-1", "viewer").status == 404


@requires_postgres
def test_a_retry_after_a_lost_start_pins_what_the_workflow_runs_on(
    pinning_api: tuple[Api, LosingStarts],
) -> None:
    api, starts = pinning_api
    adopt(api, THIRTY, project="proj-a")
    lost = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert lost.status == 503  # the engine took it; the API's transaction rolled back
    started_on = states.to_record(starts.tables["ITEM-1"])
    adopt(
        api,
        TABLE.replace('probe = true\nlimit = "10m"', 'probe = true\nlimit = "45m"', 1),
        project="proj-a",
    )
    admit_ok(api, "ITEM-1")  # the retry: the workflow exists, the item is stored now
    pinned = api.ws("GET", "/items/ITEM-1", "viewer").body["definitions"]["state-table"]
    assert pinned["version"] == 1
    assert states.to_record(starts.tables["ITEM-1"]) == started_on  # the start taken first
    with api.db() as conn:
        merged = conn.execute(
            "SELECT merged_states FROM sortyard.item_spec WHERE item_id = 'ITEM-1'"
        ).fetchone()
    assert merged == (["merged"],)


# --- first-start recovery (sy-admission-first-start-recovery) ---------------------------------


class RacingStarts(LosingStarts):
    """`LosingStarts`, and `race`: a start no pin was kept for (an admission from before pins)
    lands just before the next one, which the engine then refuses as already started."""

    def __init__(self) -> None:
        super().__init__()
        self.lost = False
        self.race = False

    def __call__(self, tenant: str, item: str, risk_tier: str, table: states.StateTable) -> None:
        if self.race:
            self.race = False
            FakeStarts.__call__(self, tenant, item, risk_tier, states.shipped())
        super().__call__(tenant, item, risk_tier, table)


@pytest.fixture
def recovering() -> Iterator[tuple[Api, RacingStarts, dict[str, bool]]]:
    """The API as deployed (pins committed on a connection of their own), whose installation's
    workflow markers a test may flip."""
    starts = RacingStarts()
    markers = starts.markers
    where: dict[str, str] = {}

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(where["dsn"], autocommit=True)

    kernel = handlers.Kernel(
        {LANE.name: LANE}, starts, connect, lambda: dict(markers), starts.started_with
    )
    for api in running_api(kernel=kernel):
        where["dsn"] = api.conninfo
        yield api, starts, markers


def kept_pin(api: Api, item: str) -> Any:
    with api.db() as conn:
        return conn.execute(
            "SELECT table_record, definitions FROM sortyard.item_pin WHERE item_id = %s", [item]
        ).fetchone()


@requires_postgres
def test_case_1_a_lost_start_retried_identically_is_the_same_item_and_run(
    recovering: tuple[Api, RacingStarts, dict[str, bool]],
) -> None:
    api, starts, _ = recovering
    starts.lost = True
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    again = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert again.status == 201, again.body
    assert again.body["id"] == "ITEM-1"
    assert starts.sent == ["ITEM-1"]  # no second start sent: the run is read back


@requires_postgres
def test_case_2_a_lost_start_retried_with_another_spec_is_refused_and_writes_nothing(
    recovering: tuple[Api, RacingStarts, dict[str, bool]],
) -> None:
    api, starts, _ = recovering
    starts.lost = True
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    started_on = states.to_record(starts.tables["ITEM-1"])
    pinned = kept_pin(api, "ITEM-1")
    other = {**body("ITEM-1"), "spec": {**SPEC, "outcome": "Something else entirely."}}
    refused = api.ws("POST", "/items", "operator", other)
    assert refused.status == 409, refused.body
    assert api.ws("GET", "/items/ITEM-1", "viewer").status == 404  # nothing written
    assert kept_pin(api, "ITEM-1") == pinned
    assert starts.sent == ["ITEM-1"]  # the engine's run is unchanged
    assert states.to_record(starts.tables["ITEM-1"]) == started_on
    # The request the engine's run was started for is still admitted as that run.
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 201


@requires_postgres
def test_case_2_a_lost_start_retried_under_flipped_markers_is_refused_and_writes_nothing(
    recovering: tuple[Api, RacingStarts, dict[str, bool]],
) -> None:
    api, starts, markers = recovering
    starts.lost = True
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    markers["merge_gate"] = True  # the installation turned the merge gate's routes on since
    refused = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert refused.status == 409, refused.body
    assert api.ws("GET", "/items/ITEM-1", "viewer").status == 404
    assert [s[1] for s in starts.started] == ["ITEM-1"]
    markers["merge_gate"] = False  # flipped back: the same request recovers its run
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 201
    assert starts.sent == ["ITEM-1"]


@requires_postgres
def test_case_4_a_legacy_start_landing_before_ours_survives_and_the_pin_matches_it(
    recovering: tuple[Api, RacingStarts, dict[str, bool]],
) -> None:
    api, starts, _ = recovering
    adopt(api, THIRTY, project="proj-a")  # a new start would run on a table of its own
    starts.race = True
    admit_ok(api, "ITEM-1")
    assert [s[1] for s in starts.started] == ["ITEM-1"]  # one run: the legacy start's
    survived = states.to_record(starts.tables["ITEM-1"])
    assert survived == states.to_record(states.shipped())
    record, refs = kept_pin(api, "ITEM-1")
    assert record == survived  # the pin names what the engine's run runs on
    assert refs["state-table"]["scope"] == "default"
    item = api.ws("GET", "/items/ITEM-1", "viewer").body["definitions"]["state-table"]
    assert item["scope"] == "default"
    # An identical retry is the same item, still on the run the engine kept.
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 200
    assert [s[1] for s in starts.started] == ["ITEM-1"]


@requires_postgres
def test_case_4_a_legacy_winner_whose_refusal_is_lost_is_corrected_on_the_next_retry(
    recovering: tuple[Api, RacingStarts, dict[str, bool]],
) -> None:
    """A legacy start (on its own table, without the merge gate's routes) lands before ours and
    the engine's refusal of ours is lost too: the next retry reads the start the engine kept,
    and the item and its pin take that run's table and markers, not the tentative ones."""
    api, starts, markers = recovering
    adopt(api, THIRTY, project="proj-a")
    legacy = states.shipped()
    starts.started.append((WS, "ITEM-1", "medium"))
    starts.tables["ITEM-1"] = legacy
    starts.marked["ITEM-1"] = {"merge_gate": False}  # the legacy start's markers
    markers["merge_gate"] = True
    starts.reads_lost = 1  # our start is refused as a duplicate, and the read of the winner lost
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    assert api.ws("GET", "/items/ITEM-1", "viewer").status == 404
    again = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert again.status == 201, again.body
    assert starts.sent == ["ITEM-1"]  # the retry read the winner back, and started nothing
    record, refs = kept_pin(api, "ITEM-1")
    assert record == states.to_record(legacy)
    assert refs["state-table"]["scope"] == "default"
    item = api.ws("GET", "/items/ITEM-1", "viewer").body["definitions"]["state-table"]
    assert item["scope"] == "default"
    with api.db() as conn:
        row = conn.execute(
            "SELECT markers FROM sortyard.item_pin WHERE item_id = 'ITEM-1'"
        ).fetchone()
    assert row is not None
    assert row[0] == {"merge_gate": False}  # the markers the engine's run was started with


@requires_postgres
def test_a_lost_start_pinned_before_its_request_was_recorded_is_not_taken_by_a_retry(
    recovering: tuple[Api, RacingStarts, dict[str, bool]],
) -> None:
    """A pin kept before migration 0054 (no request, no markers) whose start the engine took:
    nothing shows the retry asks for what that run was started for, so it is refused, nothing
    written, the run unchanged."""
    api, starts, _ = recovering
    starts.lost = True
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    with api.db() as conn:  # as the release before 0054 left it
        conn.execute("SET session_replication_role = replica")
        conn.execute("UPDATE sortyard.item_pin SET request = NULL, markers = NULL")
    other = {**body("ITEM-1"), "spec": {**SPEC, "outcome": "Something else entirely."}}
    for retry in (other, body("ITEM-1")):
        refused = api.ws("POST", "/items", "operator", retry)
        assert refused.status == 409, refused.body
        assert api.ws("GET", "/items/ITEM-1", "viewer").status == 404
    assert starts.sent == ["ITEM-1"]


@requires_postgres
def test_a_legacy_winner_reconciled_in_an_item_that_rolls_back_is_reconciled_again(
    recovering: tuple[Api, RacingStarts, dict[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pin's correction to a legacy winner's table and markers is part of the item's
    transaction: when that transaction rolls back after the correction, an identical retry is
    not refused for markers this installation does not start with, and admits the run."""
    api, starts, markers = recovering
    starts.started.append((WS, "ITEM-1", "medium"))
    starts.tables["ITEM-1"] = states.shipped()
    starts.marked["ITEM-1"] = {"merge_gate": False}  # the legacy start's markers
    markers["merge_gate"] = True
    record = store.record
    failing = {"once": True}

    def record_once(*args: Any, **kwargs: Any) -> Any:
        if failing.pop("once", False):
            raise store.ApiError(503, "Service Unavailable", "lost", "engine")
        return record(*args, **kwargs)

    monkeypatch.setattr(store, "record", record_once)
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    assert api.ws("GET", "/items/ITEM-1", "viewer").status == 404
    again = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert again.status == 201, again.body
    assert [s[1] for s in starts.started] == ["ITEM-1"]  # the legacy run, alone
    assert kept_pin(api, "ITEM-1")[0] == states.to_record(states.shipped())
    with api.db() as conn:
        row = conn.execute(
            "SELECT markers FROM sortyard.item_pin WHERE item_id = 'ITEM-1'"
        ).fetchone()
    assert row is not None and row[0] == {"merge_gate": False}


@requires_postgres
def test_a_pin_without_a_request_is_reserved_before_a_start_so_a_lost_start_recovers(
    recovering: tuple[Api, RacingStarts, dict[str, bool]],
) -> None:
    """A pin kept before migration 0054 (no request, no markers) whose start the engine never
    took: the retry records its request before it sends a start, so when that start is taken
    and its answer lost, the identical retry recovers the run and another request is refused."""
    api, starts, _ = recovering
    starts.lost = True
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    starts.started.clear()  # as if the engine never took that start
    starts.tables.clear()
    with api.db() as conn:  # as the release before 0054 left it
        conn.execute("SET session_replication_role = replica")
        conn.execute("UPDATE sortyard.item_pin SET request = NULL, markers = NULL")
    starts.lost = True  # the retry's start is taken, and its answer lost
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    assert [s[1] for s in starts.started] == ["ITEM-1"]
    other = {**body("ITEM-1"), "spec": {**SPEC, "outcome": "Something else entirely."}}
    refused = api.ws("POST", "/items", "operator", other)
    assert refused.status == 409, refused.body
    again = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert again.status == 201, again.body
    assert starts.sent == ["ITEM-1", "ITEM-1"]  # no start after the one taken
    assert [s[1] for s in starts.started] == ["ITEM-1"]


@requires_postgres
def test_no_start_is_sent_before_requests_are_recorded_and_the_retry_after_recovers(
    recovering: tuple[Api, RacingStarts, dict[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before migration 0054 a new item's start could not be shown, after a lost reply, to be
    the retry's own: nothing is started (503, retryable). Once 0054 has run, the identical
    retry records its request before its start, and when that start's reply is lost too, the
    next identical retry reconciles to the same run (201, not 409)."""
    api, starts, _ = recovering
    monkeypatch.setattr(handlers, "pin_requests_ready", lambda conn: False)  # before 0054
    starts.lost = False
    waiting = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert waiting.status == 503, waiting.body
    assert starts.sent == []  # no start without a committed request digest
    assert api.ws("GET", "/items/ITEM-1", "viewer").status == 404
    monkeypatch.undo()  # migration 0054 lands
    starts.lost = True  # the retry's start is taken, and its answer lost
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    assert starts.sent == ["ITEM-1"]
    other = {**body("ITEM-1"), "spec": {**SPEC, "outcome": "Something else entirely."}}
    assert api.ws("POST", "/items", "operator", other).status == 409
    again = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert again.status == 201, again.body
    assert starts.sent == ["ITEM-1"]  # the same run, read back; no second start


@requires_postgres
def test_a_pin_without_a_request_is_not_started_before_requests_are_recorded(
    recovering: tuple[Api, RacingStarts, dict[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pin kept without a request whose start the engine never took, retried before migration
    0054: the request cannot be reserved, so no start is sent (503). After 0054 the identical
    retry reserves it with its digest, and a lost reply to that start reconciles to its run."""
    api, starts, _ = recovering
    starts.lost = True
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    starts.started.clear()  # as if the engine never took that start
    starts.tables.clear()
    starts.sent.clear()
    with api.db() as conn:  # as the release before 0054 left it
        conn.execute("SET session_replication_role = replica")
        conn.execute("UPDATE sortyard.item_pin SET request = NULL, markers = NULL")
    monkeypatch.setattr(handlers, "pin_requests_ready", lambda conn: False)  # before 0054
    for retry in (body("ITEM-1"), body("ITEM-1")):
        waiting = api.ws("POST", "/items", "operator", retry)
        assert waiting.status == 503, waiting.body
        assert starts.sent == []  # no start without a committed request digest
        assert api.ws("GET", "/items/ITEM-1", "viewer").status == 404
    monkeypatch.undo()  # migration 0054 lands
    starts.lost = True
    assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
    assert starts.sent == ["ITEM-1"]
    again = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert again.status == 201, again.body
    assert starts.sent == ["ITEM-1"]
    assert [s[1] for s in starts.started] == ["ITEM-1"]


@requires_postgres
def test_an_identical_retry_is_the_same_item_whatever_was_adopted_since(
    api: Api, starts: FakeStarts
) -> None:
    admit_ok(api, "ITEM-1")
    no_medium = TABLE.replace(', medium = "1h"', "").replace('medium = "1h", ', "")
    adopt(api, no_medium, project="proj-a")
    again = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert again.status == 200, again.body
    # A new item is checked against the table it would run on.
    refused = api.ws("POST", "/items", "operator", body("ITEM-2"))
    assert refused.status == 422 and "unknown-risk-tier" in str(refused.body), refused.body


@requires_postgres
def test_an_item_pins_the_default_policy_too(api: Api, starts: FakeStarts) -> None:
    admit_ok(api, "ITEM-1")
    with api.db() as conn:
        row = conn.execute(
            "SELECT decision_policy FROM sortyard.item_spec WHERE item_id = 'ITEM-1'"
        ).fetchone()
    assert row == (policy.to_record(policy.shipped()),)


@requires_postgres
def test_a_stored_version_that_no_longer_passes_refuses_admission(
    api: Api, starts: FakeStarts
) -> None:
    broken = TABLE.replace('owner = "merge-adapter"', 'owner = "deployer"', 1)
    doc = {
        "id": "state-table/project/proj-a",
        "workspace_id": WS,
        "version": "1",
        "source": "db",
        "kind": "state-table",
        "name": "item",
        "project_id": "proj-a",
        "text": broken,
        "record": states.to_record(states.load(broken)),
        "adopted_by": {"kind": "operator", "id": "op-operator"},
    }
    with api.db() as conn:  # adopted under rules since tightened: written as it was
        conn.execute("INSERT INTO sortyard.workflow (doc) VALUES (%s)", [Jsonb(doc)])
    refused = api.ws("POST", "/items", "operator", body("ITEM-1"))
    assert refused.status == 422 and "deployer" in str(refused.body), refused.body
    assert "ITEM-1" not in starts.tables


@requires_postgres
def test_a_project_changes_what_blocks_and_only_its_items_run_under_it(
    api: Api, starts: FakeStarts
) -> None:
    """Level 9 (SY-DEC-040, amended): a project adopts a table whose review blocks on security
    only, its next item runs under it, another project's does not."""
    mine = TABLE.replace('blocking = ["security", "data-loss"]', 'blocking = ["security"]', 1)
    assert mine != TABLE
    adopt(api, mine, project="proj-a")
    admit_ok(api, "ITEM-1")
    admit_ok(api, "ITEM-2", project="proj-b")
    assert rules_of(starts.tables["ITEM-1"]).review == {"reviewing": ("security",)}
    assert rules_of(starts.tables["ITEM-2"]).review == {"reviewing": ("security", "data-loss")}


@requires_postgres
def test_at_setting_8_a_level_9_adoption_is_refused_naming_the_setting(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(d.ADOPT_LEVEL_ENV, "8")
    asked = {"text": TABLE, "project_id": "proj-b"}
    refused = api.ws("POST", "/definitions/state-table/versions", "operator", asked)
    assert refused.status == 422 and d.ADOPT_LEVEL_ENV in str(refused.body), refused.body


def test_a_database_not_yet_migrated_answers_from_the_deployment_policy() -> None:
    def unmigrated() -> Any:
        raise psycopg.errors.UndefinedColumn("column decision_policy does not exist")

    built = build(
        connect=unmigrated,
        lanes={LANE.name: LANE},
        github=MagicMock(),
        jobs=MagicMock(),
        config=MagicMock(),
        probes={"runner-pool": MagicMock()},
        choose=MagicMock(),
        policy=policy.load(
            'version = 1\n[[rules]]\ncause = "limit"\nanswer = "wait"\nreverse = "r"\n'
        ),
    )
    question = {"tenant": WS, "item": "X", "state": "checking", "cause": "limit"}
    assert built.decide(question) == {"answer": "wait", "reverse": "r"}


@requires_postgres
def test_before_migration_0021_admission_and_the_item_reads_run_as_the_release_before(
    api: Api, starts: FakeStarts
) -> None:
    """An upgrade starts the new pods before its migration Job: until 0021 is applied the item
    pins nothing, and its reads, the queue and the scheduler answer as before."""
    from sortyard.kernel import store

    with api.db() as conn:
        conn.execute("DROP TABLE sortyard.item_pin")
        conn.execute(
            "ALTER TABLE sortyard.item_spec DROP COLUMN definitions, DROP COLUMN merged_states,"
            " DROP COLUMN decision_policy"
        )
    store._PINS_READY = False
    try:
        admit_ok(api, "ITEM-1")
        assert api.ws("GET", "/items/ITEM-1", "viewer").body["definitions"] is None
        assert api.ws("GET", "/items/ITEM-1/timeline", "viewer").body["definitions"] is None
        assert api.ws("GET", "/projects/proj-a/queue", "viewer").status == 200
        assert states.to_record(starts.tables["ITEM-1"]) == states.to_record(states.shipped())
    finally:
        store._PINS_READY = False  # the next test's database has 0021


@requires_postgres
def test_a_retry_after_migration_0021_of_a_start_taken_before_it_admits_as_that_start(
    pinning_api: tuple[Api, LosingStarts],
) -> None:
    """A start taken before 0021 (nothing pinned, its answer lost), retried after it with a
    table adopted meanwhile: the item is stored as the start was made, on the image's table."""
    from sortyard.kernel import store

    api, starts = pinning_api
    store._PINS_READY = False
    with api.db() as conn:  # the database before 0021, for the first attempt
        conn.execute("ALTER TABLE sortyard.item_pin RENAME TO item_pin_later")
    try:  # this release sends no start it cannot record the request of (migration 0054)
        assert api.ws("POST", "/items", "operator", body("ITEM-1")).status == 503
        assert starts.sent == []
    finally:
        with api.db() as conn:
            conn.execute("ALTER TABLE sortyard.item_pin_later RENAME TO item_pin")
        store._PINS_READY = False
    starts.started.append((WS, "ITEM-1", "medium"))  # the release before 0021's start, taken
    starts.tables["ITEM-1"] = states.shipped()
    starts.marked["ITEM-1"] = {"merge_gate": False}  # what it was started with
    first = states.to_record(starts.tables["ITEM-1"])
    assert first == states.to_record(states.shipped())
    adopt(api, THIRTY, project="proj-a")
    admit_ok(api, "ITEM-1")
    pinned = api.ws("GET", "/items/ITEM-1", "viewer").body["definitions"]
    assert pinned["state-table"]["scope"] == "default"
    with api.db() as conn:
        row = conn.execute(
            "SELECT decision_policy FROM sortyard.item_spec WHERE item_id = 'ITEM-1'"
        ).fetchone()
    assert row == (None,)  # the deployment's policy answers it, as it did the first attempt


@requires_postgres
def test_admission_pins_no_flake_signatures_and_a_later_signature_applies(
    api: Api, starts: FakeStarts
) -> None:
    """CASE 4 (sy-concierge-routine-stops): an item pins the state table, decision policy,
    environment, layer stack and dependency set as before, and no flake signatures; a signature
    adopted after it was admitted is the one it is matched against."""
    from sortyard import flakes

    admit_ok(api, "ITEM-1")
    pinned_kinds = {
        d.STATE_TABLE,
        d.DECISION_POLICY,
        d.ENVIRONMENT,
        d.LAYER_STACK,
        d.DEPENDENCY_SET,
    }
    with api.db() as conn:
        row = conn.execute(
            "SELECT definitions FROM sortyard.item_spec WHERE item_id = 'ITEM-1'"
        ).fetchone()
    assert row is not None and set(row[0]) == pinned_kinds
    assert set(api.ws("GET", "/items/ITEM-1", "viewer").body["definitions"]) == pinned_kinds
    test, output = "tests/test_x.py::test_y", "E   TimeoutError: read timed out\n"
    text = (
        f"[[signature]]\ntest = '{test}'\npattern = 'TimeoutError: read timed out'\n"
        "evidence = 'Times out on the shared runner one run in thirty.'\n"
    )
    assert adopt(api, text, project="proj-a", kind=d.FLAKE_SIGNATURES) == 1
    with api.db() as conn:
        signatures = d.resolve(conn, WS, d.FLAKE_SIGNATURES, "proj-a")
    assert signatures.version == 1
    found = flakes.match(signatures.record, test, output)
    assert found is not None and found["test"] == test
    # The item admitted before still pins only what it pinned.
    assert set(api.ws("GET", "/items/ITEM-1", "viewer").body["definitions"]) == pinned_kinds


# The layer stack (sy-layered-persistence): a registry kind, pinned per item at admission.

STACK = layers.image_text()
#: A project's own stack: the image's with the job-class layer only for builds and fixes.
STACK_BUILD_ONLY = STACK.replace(
    'source = "job-class-memory"\n', 'source = "job-class-memory"\nmodes = ["build", "fix"]\n', 1
)
#: A stack that opens the item layer to writes (R10: refused).
STACK_OPEN_ITEM = STACK.replace(
    'source = "item-record"\nwritable = false', 'source = "item-record"\nwritable = true', 1
)


def pin_of(api: Api, item: str) -> dict[str, Any]:
    """The definitions an item was admitted under (item_spec.definitions, and item_pin's when
    kept: the same)."""
    with api.db() as conn:
        row = conn.execute(
            "SELECT s.definitions, p.definitions FROM sortyard.item_spec AS s"
            " LEFT JOIN sortyard.item_pin AS p USING (workspace_id, item_id)"
            " WHERE s.item_id = %s",
            (item,),
        ).fetchone()
    assert row is not None
    spec, pin = row
    assert pin in (None, spec)  # item_pin is kept when the kernel has a connection of its own
    return dict(spec)


@requires_postgres
def test_a_project_checks_adopts_and_resolves_a_layer_stack(api: Api) -> None:
    """CASE 5. checkDefinition and adoptDefinitionVersion take kind layer-stack for a project;
    getEffectiveDefinition gives that project its version and another project the image's."""
    path = "/definitions/layer-stack"
    checked = api.ws("POST", f"{path}/check", "operator", {"text": STACK_BUILD_ONLY})
    assert checked.status == 200 and checked.body == {"ok": True, "errors": []}, checked.body
    refused = api.ws("POST", f"{path}/check", "operator", {"text": STACK_OPEN_ITEM})
    assert refused.status == 200 and refused.body["ok"] is False
    assert any("'item'" in e for e in refused.body["errors"]), refused.body
    asked = {"text": STACK_OPEN_ITEM, "project_id": "proj-a"}
    assert api.ws("POST", f"{path}/versions", "operator", asked).status == 422
    assert adopt(api, STACK_BUILD_ONLY, project="proj-a", kind="layer-stack") == 1
    mine = api.ws("GET", f"{path}?project_id=proj-a", "viewer")
    assert mine.status == 200, mine.body
    assert (mine.body["scope"], mine.body["project_id"], mine.body["version"]) == (
        "project",
        "proj-a",
        1,
    )
    assert mine.body["text"] == STACK_BUILD_ONLY
    other = api.ws("GET", f"{path}?project_id=proj-b", "viewer")
    assert other.status == 200, other.body
    assert (other.body["scope"], other.body["version"]) == ("default", None)
    assert other.body["text"] == STACK
    default = api.ws("GET", f"{path}/default", "viewer")
    assert default.status == 200 and default.body["text"] == STACK


@requires_postgres
def test_an_item_pins_the_layer_stack_it_was_admitted_under(api: Api) -> None:
    """CASE 6. An item admitted after version 1 pins it; after version 2, the next item pins 2
    and the first still names 1."""
    adopt(api, STACK_BUILD_ONLY, project="proj-a", kind="layer-stack")
    admit_ok(api, "ITEM-1")
    one = {"kind": "layer-stack", "scope": "project", "project_id": "proj-a", "version": 1}
    assert pin_of(api, "ITEM-1")["layer-stack"] == one
    assert adopt(api, STACK, project="proj-a", kind="layer-stack") == 2
    admit_ok(api, "ITEM-2")
    assert pin_of(api, "ITEM-2")["layer-stack"] == {**one, "version": 2}
    assert pin_of(api, "ITEM-1")["layer-stack"] == one
    assert api.ws("GET", "/items/ITEM-1", "viewer").body["definitions"]["layer-stack"] == one
    # The pinned version composes as adopted: no job-class layer for a review.
    with api.db() as conn:
        first = d.version(conn, WS, d.LAYER_STACK, 1, "proj-a")
    assert first is not None
    names = [layer.name for layer in layers.compose(first.record, "review")]
    assert "job-class" not in names


@requires_postgres
def test_an_item_with_no_layer_stack_adopted_pins_the_default(api: Api) -> None:
    """CASE 7. With nothing adopted the pin names the image's stack (scope default, version
    null); the state table and decision policy pin as before."""
    adopt(api, THIRTY, project="proj-a")
    admit_ok(api, "ITEM-1")
    pin = pin_of(api, "ITEM-1")
    assert pin["layer-stack"] == {
        "kind": "layer-stack",
        "scope": "default",
        "project_id": None,
        "version": None,
    }
    assert pin["state-table"] == {
        "kind": "state-table",
        "scope": "project",
        "project_id": "proj-a",
        "version": 1,
    }
    assert pin["decision-policy"] == {
        "kind": "decision-policy",
        "scope": "default",
        "project_id": None,
        "version": None,
    }
    assert set(pin) == {
        "state-table",
        "decision-policy",
        "environment",
        "dependency-set",
        "layer-stack",
    }
