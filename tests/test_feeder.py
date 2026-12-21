"""Acceptance: `sortyard-feeder`, lanes that admit their next backlog entry by themselves (I127).

Against the real API service in-process (tests/api_harness.py) on a migrated database, through
the public API (admitBacklogEntry) with the feeder's own break-glass operator token:

- a fed lane fills its free slots from the project's open entries in rank order, and stops at
  its `slots`; an entry blocked by an item that has not merged is passed over;
- a slot freed by a merge is filled on the next pass, and a blocker's merge readies its entry;
- a refused entry is recorded with the API's reasons and not tried again until it changes;
- a lane that is not fed is never fed;
- only an entry whose spec runs on platform is admitted: one saying so, or naming no runner on a
  lane whose default (its first runner) is platform (sy-runner-defaults-from-lane); "local-agent",
  never;
- an entry a filer created is taken only by a lane that says take-filed;
- a withdrawn blocker never readies its entry; a refusal stands six hours for an unchanged one;
- an answer about the feeder's own binding (403) is not kept as the entry's refusal;
- the admission's audit entry names the feeder's accountable human.
"""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard.api import auth, handlers
from sortyard.kernel import capabilities
from sortyard.kernel.ledger import Ledger
from sortyard.services import feeder
from sortyard.services.red_main import OperatorTokens
from tests.api_harness import WS, Api, FakeStarts, role_binding, running_api
from tests.pg import requires_postgres
from tests.test_tracker_view import enter

LANE = capabilities.load(capabilities.example_text())  # slots = 2
SPEC: dict[str, Any] = {
    "outcome": "the lane feeds itself",
    "acceptance": [{"test": "tests/test_feeder.py", "name": "it is fed"}],
    "runner": "platform",
    # A platform spec is bounded (admission's consistency check): named cases, an out of scope.
    "cases": ["CASE 1. The lane is fed.", "OUT OF SCOPE: anything else."],
}
FILE = f"""version = 1
[[lanes]]
lane = "{LANE.name}"
project = "proj-b"
role-binding = "rb-operator"
on-behalf-of = "feeder-human"
"""


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))


def entry(
    api: Api, eid: str, rank: float, spec: dict[str, Any] | None = None, **fields: Any
) -> None:
    columns = {"lane": LANE.name, "repository": "example/app", "blocked_by": [], **fields}
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.backlog_entry (workspace_id, id, project_id, title, spec,"
            " lane, repository, blocked_by, rank, source, created_hash)"
            " VALUES (%s, %s, 'proj-b', %s, %s, %s, %s, %s, %s, 'native', 'seeded')",
            [
                WS,
                eid,
                f"Entry {eid}",
                Jsonb(SPEC if spec is None else spec),
                columns["lane"],
                columns["repository"],
                columns["blocked_by"],
                rank,
            ],
        )


def make(api: Api, text: str = FILE) -> feeder.Feeder:
    """A feeder on the API's database, from a feeder file."""
    fed = feeder.load_fed(text, {LANE.name: LANE})

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(api.conninfo, autocommit=True)

    apis = {
        f.lane.name: feeder.BacklogApi(
            api.base, WS, OperatorTokens(connect, f.role_binding, f.on_behalf_of)
        )
        for f in fed
    }
    return feeder.Feeder(connect, WS, apis, fed)


def states(api: Api, *ids: str) -> dict[str, str]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT id, state FROM sortyard.backlog_entry WHERE workspace_id = %s AND id = ANY(%s)",
            [WS, list(ids)],
        ).fetchall()
    return dict(rows)


def merge(api: Api, item: str) -> None:
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    now = datetime.now(UTC)
    enter(ledger, item, 1, "admitted", now)
    enter(ledger, item, 2, "merged", now)


@requires_postgres
def test_a_fed_lane_fills_its_slots_in_rank_order_and_refills_after_a_merge(api: Api) -> None:
    entry(api, "fd-blocked", 1.0, blocked_by=["fd-first"])  # top, but waits on an unmerged one
    entry(api, "fd-first", 2.0)
    entry(api, "fd-second", 3.0)
    entry(api, "fd-third", 4.0)
    fed = make(api)
    done = fed.run_once()
    assert [(a.entry, a.status) for a in done] == [("fd-first", 201), ("fd-second", 201)]
    assert states(api, "fd-blocked", "fd-third") == {"fd-blocked": "open", "fd-third": "open"}
    assert fed.run_once() == [], "two slots, two items not ended: nothing more"
    merge(api, "fd-first")
    # fd-blocked's blocker has merged and it ranks first: it takes the freed slot.
    assert [a.entry for a in fed.run_once()] == ["fd-blocked"]
    merge(api, "fd-second")
    assert [a.entry for a in fed.run_once()] == ["fd-third"]
    with api.db() as conn:
        doc = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'kind' = 'item'"
            " AND doc -> 'object' ->> 'id' = 'fd-third' AND action = 'create'"
        ).fetchone()
    assert doc is not None
    assert "feeder-human" in str(doc[0].get("on_behalf_of")), doc[0]


@requires_postgres
def test_a_refusal_is_recorded_and_not_retried_until_the_entry_changes(api: Api) -> None:
    entry(api, "fd-bad", 1.0, repository="example/undeclared")
    entry(api, "fd-good", 2.0)
    fed = make(api)
    done = fed.run_once()
    assert [(a.entry, a.status) for a in done] == [("fd-bad", 422), ("fd-good", 201)]
    assert done[0].reason, "the API's reasons are kept"
    with api.db() as conn:
        row = conn.execute(
            "SELECT status, reason FROM sortyard.backlog_admit_refusal WHERE entry_id = 'fd-bad'"
        ).fetchone()
    assert row is not None and row[0] == 422 and row[1] == done[0].reason
    assert fed.run_once() == [], "a slot is free, but the refused entry has not changed"
    # The entry is corrected through the API: it is tried again, and admitted.
    fixed = api.ws("PATCH", "/backlog/fd-bad", "operator", {"repository": "example/app"})
    assert fixed.status == 200, fixed.body
    assert [(a.entry, a.status) for a in fed.run_once()] == [("fd-bad", 201)]


@requires_postgres
def test_a_lane_that_is_not_fed_is_never_fed(api: Api) -> None:
    entry(api, "fd-alone", 1.0)
    assert make(api, "version = 1\nlanes = []\n").run_once() == []
    assert states(api, "fd-alone") == {"fd-alone": "open"}


def test_the_feeder_file_is_read_whole() -> None:
    lanes = {LANE.name: LANE}
    assert [f.lane.name for f in feeder.load_fed(FILE, lanes)] == [LANE.name]
    for bad in (
        "version = 2\nlanes = []\n",
        FILE.replace('lane = "example"', 'lane = "nowhere"'),
        FILE + FILE.split("\n", 1)[1],  # the same lane twice
        FILE.replace('on-behalf-of = "feeder-human"\n', ""),
        FILE + 'extra = "x"\n',
        FILE + 'take-filed = "yes"\n',
    ):
        with pytest.raises(ValueError):
            feeder.load_fed(bad, lanes)


def test_build_names_what_is_missing() -> None:
    with pytest.raises(ValueError, match="SORTYARD_FEEDER_CONFIG"):
        feeder.build({})


@requires_postgres
def test_an_entry_a_filer_created_is_taken_only_where_the_lane_says_so(api: Api) -> None:
    body = {
        "id": "fd-filed",
        "project_id": "proj-b",
        "title": "Filed by an outside agent",
        "spec": SPEC,
        "lane": LANE.name,
        "repository": "example/app",
    }
    filed = api.ws("POST", "/backlog", "filer", body)
    assert filed.status == 201, filed.body
    assert make(api).run_once() == [], "a filer may file work, not start it"
    assert states(api, "fd-filed") == {"fd-filed": "open"}
    taking = make(api, FILE + "take-filed = true\n")
    assert [(a.entry, a.status) for a in taking.run_once()] == [("fd-filed", 201)]


@requires_postgres
def test_a_withdrawn_blocker_never_readies_and_a_refusal_stands_six_hours(api: Api) -> None:
    entry(api, "fd-gone", 1.0)
    entry(api, "fd-waits", 2.0, blocked_by=["fd-gone"])
    entry(api, "fd-bad6", 3.0, repository="example/undeclared")
    fed = make(api)
    assert [a.entry for a in fed.run_once()] == ["fd-gone", "fd-bad6"]
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    now = datetime.now(UTC)
    enter(ledger, "fd-gone", 1, "admitted", now)
    enter(ledger, "fd-gone", 2, "withdrawn", now)
    assert fed.run_once() == [], "withdrawn is not merged; the refusal stands"
    with api.db() as conn:
        conn.execute(
            "UPDATE sortyard.backlog_admit_refusal SET refused_at = now() - interval '7 hours'"
            " WHERE entry_id = 'fd-bad6'"
        )
    assert [(a.entry, a.status) for a in fed.run_once()] == [("fd-bad6", 422)]
    assert states(api, "fd-waits") == {"fd-waits": "open"}


@requires_postgres
def test_an_answer_about_the_feeders_own_binding_is_not_the_entrys_refusal(api: Api) -> None:
    entry(api, "fd-viewer", 1.0)
    viewer = make(api, FILE.replace("rb-operator", "rb-viewer"))
    assert viewer.run_once() == []
    with api.db() as conn:
        kept = conn.execute("SELECT count(*) FROM sortyard.backlog_admit_refusal").fetchone()
    assert kept == (0,)
    assert [a.entry for a in make(api).run_once()] == ["fd-viewer"]


@requires_postgres
def test_an_item_waiting_on_an_unmerged_blocker_does_not_stop_the_feeding(api: Api) -> None:
    """The lane's two slots: one item queued and ready, one admitted by hand that waits on it.
    The waiting one holds no slot (the scheduler would not grant it one), so one is left."""
    entry(api, "fd-head", 1.0)
    entry(api, "fd-tail", 2.0, blocked_by=["fd-head"])
    entry(api, "fd-next", 3.0)
    for eid in ("fd-head", "fd-tail"):
        admitted = api.ws("POST", f"/backlog/{eid}/admit", "operator", {})
        assert admitted.status == 201, admitted.body
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    now = datetime.now(UTC)
    enter(ledger, "fd-head", 1, "admitted", now)
    enter(ledger, "fd-tail", 1, "admitted", now)
    assert [a.entry for a in make(api).run_once()] == ["fd-next"]


@requires_postgres
def test_only_an_entry_for_the_platform_runner_is_admitted(api: Api) -> None:
    local = {**SPEC, "runner": "local-agent"}
    unflagged = {k: v for k, v in SPEC.items() if k != "runner"}
    entry(api, "fd-local", 1.0, spec=local)
    entry(api, "fd-unflagged", 2.0, spec=unflagged)
    fed = make(api)
    # No runner: the lane's default, platform (sy-runner-defaults-from-lane); local-agent never.
    assert [a.entry for a in fed.run_once()] == ["fd-unflagged"]
    assert states(api, "fd-local", "fd-unflagged") == {
        "fd-local": "open",
        "fd-unflagged": "admitted",
    }
    assert fed.run_once() == [], "local-agent: never fed"
    read = api.ws("GET", "/items/fd-unflagged", "viewer")
    assert read.status == 200 and read.body["spec"]["runner"] == "platform", read.body


def needs_of(api: Api, item: str) -> list[str]:
    with api.db() as conn:
        row = conn.execute(
            "SELECT needs FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
            [WS, item],
        ).fetchone()
    assert row is not None, f"no item {item}"
    return list(row[0])


@requires_postgres
def test_an_entry_the_feeder_admits_lists_the_needs_the_entry_declares(api: Api) -> None:
    """estate-gitops#389 review: the feeder admits with no body, so the entry's own declared
    needs must reach the item and the lane's capability check, as a person's admission with
    `needs` in its body does."""
    body = {
        "id": "fd-needs",
        "project_id": "proj-b",
        "title": "Needs a service",
        "spec": SPEC,
        "lane": LANE.name,
        "repository": "example/app",
        "needs": ["service:cluster-api"],
    }
    created = api.ws("POST", "/backlog", "operator", body)
    assert created.status == 201, created.body
    assert created.body["needs"] == ["service:cluster-api"]
    assert [a.entry for a in make(api).run_once()] == ["fd-needs"]
    assert "service:cluster-api" in needs_of(api, "fd-needs")


def _binding(api: Api, rb: str, operator: str, *, project: str | None, state: str) -> None:
    api.insert(
        "operator",
        {
            "id": operator,
            "workspace_id": WS,
            "subject": f"oidc|{operator}",
            "display_name": operator,
            "state": state,
        },
    )
    binding = role_binding(rb, "operator", operator, "operator")
    if project is not None:
        binding["scope"] = {"kind": "project", "ref": project}
    api.insert("role_binding", binding)


def _fed(api: Api, rb: str) -> feeder.Feeder:
    return make(api, FILE.replace("rb-operator", rb))


@requires_postgres
def test_a_feeder_whose_binding_cannot_admit_says_so_and_exits(
    api: Api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """estate-gitops#389 review: a fed lane whose role binding could not admit its project's
    entries stops the feeder at its start (exit 2, naming why), so its pod restarts where a
    person looks: never bootstrapped, not admin or operator, scoped to another project, its
    operator disabled. One that can (an operator binding for the project, an admin) starts."""
    _binding(api, "rb-proj-b", "op-proj-b", project="proj-b", state="active")
    _binding(api, "rb-proj-z", "op-proj-z", project="proj-z", state="active")
    _binding(api, "rb-disabled", "op-disabled", project="proj-b", state="disabled")
    assert make(api).binding_problems() == []
    assert _fed(api, "rb-proj-b").binding_problems() == []
    assert _fed(api, "rb-admin").binding_problems() == []
    assert _fed(api, "rb-never").binding_problems() == [
        "rb-never: no such role binding in the workspace"
    ]
    assert _fed(api, "rb-viewer").binding_problems() == [
        "rb-viewer: role 'viewer' cannot admit (admin or operator)"
    ]
    assert _fed(api, "rb-proj-z").binding_problems() == [
        "rb-proj-z: scoped to project 'proj-z', not 'proj-b'"
    ]
    assert _fed(api, "rb-disabled").binding_problems() == ["rb-disabled: its operator is disabled"]
    monkeypatch.setattr(feeder, "build", lambda env: (_fed(api, "rb-never"), 60.0))
    assert feeder.main(["--once"]) == 2
    assert "rb-never" in capsys.readouterr().err


def withdrawn_item(api: Api, iid: str) -> None:
    """An item `iid` admitted through admitItem, then withdrawn: an ended, unmerged item."""
    body = {
        "id": iid,
        "project_id": "proj-b",
        "title": f"Item {iid}",
        "lane": LANE.name,
        "repository": "example/app",
        "spec": SPEC,
    }
    admitted = api.ws("POST", "/items", "operator", body)
    assert admitted.status == 201, admitted.body
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    now = datetime.now(UTC)
    enter(ledger, iid, 1, "admitted", now)
    enter(ledger, iid, 2, "withdrawn", now)


def item_ids(api: Api) -> set[str]:
    with api.db() as conn:
        rows = conn.execute("SELECT id FROM sortyard.item WHERE workspace_id = %s", [WS])
        return {row[0] for row in rows.fetchall()}


@requires_postgres
def test_case_1_2_an_entry_naming_a_withdrawn_item_is_admitted_under_a_fresh_id(api: Api) -> None:
    """sy-feeder-admit-ended-id-under-new-id: CASE 1, an open entry X whose id names a withdrawn
    item is admitted as a new item whose id differs from X and every other item's; CASE 2, an
    entry Y blocked by [X] waits while that new item is open and readies when it merges."""
    withdrawn_item(api, "fd-redo")
    withdrawn_item(api, "fd-redo-v2")  # the first fresh id is taken too: the next is used
    before = item_ids(api)
    entry(api, "fd-redo", 1.0)
    entry(api, "fd-after", 2.0, blocked_by=["fd-redo"])
    fed = make(api)
    done = fed.run_once()
    assert [(a.entry, a.status) for a in done] == [("fd-redo", 201)], done
    assert states(api, "fd-redo", "fd-after") == {"fd-redo": "admitted", "fd-after": "open"}
    new = item_ids(api) - before
    assert len(new) == 1, new
    (fresh,) = new
    assert fresh != "fd-redo" and fresh not in before
    assert fresh.startswith("fd-redo")
    seen = api.ws("GET", "/backlog/fd-redo", "operator")
    assert seen.status == 200 and seen.body["item_id"] == fresh, seen.body
    # CASE 2: the new item is open, so Y stays blocked (one slot is still free).
    assert fed.run_once() == []
    assert states(api, "fd-after") == {"fd-after": "open"}
    merge(api, fresh)
    assert [(a.entry, a.status) for a in fed.run_once()] == [("fd-after", 201)]
    with api.db() as conn:
        links = conn.execute(
            "SELECT blocked_by FROM sortyard.item_link WHERE workspace_id = %s"
            " AND item_id = 'fd-after'",
            [WS],
        ).fetchall()
    assert links == [(fresh,)], "Y's item waits on the new item, not the withdrawn one"


@requires_postgres
def test_case_3_an_entry_naming_no_item_is_admitted_under_its_own_id(api: Api) -> None:
    entry(api, "fd-own", 1.0)
    assert [(a.entry, a.status) for a in make(api).run_once()] == [("fd-own", 201)]
    assert "fd-own" in item_ids(api)
    seen = api.ws("GET", "/backlog/fd-own", "operator")
    assert seen.status == 200 and seen.body["item_id"] == "fd-own", seen.body


class LosingStarts(FakeStarts):
    """Starts as the engine does; `lose` makes the next start's answer lost (a timeout)."""

    def __init__(self) -> None:
        super().__init__()
        self.lose = False

    def __call__(self, tenant: str, item: str, risk_tier: str, table: Any) -> None:
        super().__call__(tenant, item, risk_tier, table)
        if self.lose:
            self.lose = False
            raise TimeoutError("the answer was lost")


@pytest.fixture
def losing() -> Iterator[tuple[Api, LosingStarts]]:
    """The API with a kernel that commits pins on a connection of its own, as deployed."""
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


def admit_entry(api: Api, eid: str) -> Any:
    return api.ws("POST", f"/backlog/{eid}/admit", "operator")


@requires_postgres
def test_case_1_the_admission_answers_and_audits_the_new_item(api: Api) -> None:
    """CASE 1 through admitBacklogEntry: the first answer (201) and the audit entry's after
    name the new item and its state, never the withdrawn one; a retry answers the same."""
    withdrawn_item(api, "fd-say")
    entry(api, "fd-say", 1.0)
    reply = admit_entry(api, "fd-say")
    assert reply.status == 201, reply.body
    fresh = reply.body["item"]["id"]
    assert fresh == "fd-say-v2"
    assert reply.body["entry"]["id"] == "fd-say"
    assert reply.body["entry"]["item_id"] == fresh, reply.body["entry"]
    with api.db() as conn:
        found = conn.execute(
            "SELECT state FROM sortyard.item WHERE workspace_id = %s AND id = %s", [WS, fresh]
        ).fetchone()
        audited = conn.execute(
            "SELECT doc -> 'after' FROM sortyard.audit_log"
            " WHERE doc -> 'object' ->> 'kind' = 'backlog_entry'"
            " AND doc -> 'object' ->> 'id' = 'fd-say' AND doc -> 'after' ->> 'state' = 'admitted'",
        ).fetchone()
    assert found is not None and audited is not None
    ((item_state,), (after,)) = (found, audited)
    assert item_state != "withdrawn"
    assert reply.body["entry"]["item_state"] == item_state
    assert after["item_id"] == fresh and after["item_state"] == item_state, after
    again = admit_entry(api, "fd-say")
    assert again.status == 200 and again.body["entry"]["item_id"] == fresh


@requires_postgres
def test_case_1_a_fresh_id_another_admission_holds_is_not_taken(api: Api) -> None:
    """An admission of `<X>-v2` under way (holding admission's lock) is not raced: X is
    admitted as `<X>-v3`."""
    withdrawn_item(api, "fd-race")
    entry(api, "fd-race", 1.0)
    with psycopg.connect(api.conninfo) as other:
        other.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"admit:{WS}:fd-race-v2"])
        reply = admit_entry(api, "fd-race")
        other.rollback()
    assert reply.status == 201, reply.body
    assert reply.body["item"]["id"] == "fd-race-v3"
    assert reply.body["entry"]["item_id"] == "fd-race-v3"


@requires_postgres
def test_case_1_a_fresh_id_another_admission_left_pinned_is_not_taken(
    losing: tuple[Api, LosingStarts],
) -> None:
    """An admitItem of `<X>-v2` whose start timed out left its pin and workflow, no item: the
    id is that admission's, so X is admitted as `<X>-v3`."""
    api, starts = losing
    withdrawn_item(api, "fd-pin")
    starts.lose = True
    lost = api.ws(
        "POST",
        "/items",
        "operator",
        {
            "id": "fd-pin-v2",
            "project_id": "proj-b",
            "title": "Another",
            "lane": LANE.name,
            "repository": "example/app",
            "spec": SPEC,
        },
    )
    assert lost.status == 503, lost.body
    assert "fd-pin-v2" not in item_ids(api)
    entry(api, "fd-pin", 1.0)
    reply = admit_entry(api, "fd-pin")
    assert reply.status == 201, reply.body
    assert reply.body["item"]["id"] == "fd-pin-v3"


@requires_postgres
def test_case_1_a_retry_after_a_lost_start_admits_the_id_it_reserved(
    losing: tuple[Api, LosingStarts],
) -> None:
    """The entry's own admission whose start timed out: its retry takes the id it reserved,
    whose workflow is already started, not a further one."""
    api, starts = losing
    withdrawn_item(api, "fd-lost")
    entry(api, "fd-lost", 1.0)
    starts.lose = True
    assert admit_entry(api, "fd-lost").status == 503
    assert states(api, "fd-lost") == {"fd-lost": "open"}
    reply = admit_entry(api, "fd-lost")
    assert reply.status == 201, reply.body
    assert reply.body["item"]["id"] == "fd-lost-v2"
    assert reply.body["entry"]["item_id"] == "fd-lost-v2"
    assert [s[1] for s in starts.started].count("fd-lost-v2") == 1
    assert not any(s[1] == "fd-lost-v3" for s in starts.started)


@pytest.fixture
def unreadable() -> Iterator[tuple[Api, LosingStarts, handlers.Kernel]]:
    """`losing`, on an engine whose starts this installation cannot read back (no
    `Kernel.started`); a test may give it one."""
    starts = LosingStarts()
    where: dict[str, str] = {}

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(where["dsn"], autocommit=True)

    kernel = handlers.Kernel({LANE.name: LANE}, starts, connect, lambda: dict(starts.markers))
    for api in running_api(kernel=kernel):
        where["dsn"] = api.conninfo
        yield api, starts, kernel


@requires_postgres
def test_a_retry_whose_duplicate_start_cannot_be_read_back_keeps_the_original_id(
    unreadable: tuple[Api, LosingStarts, handlers.Kernel],
) -> None:
    """A start that pinned nothing (merge gate off) holds the entry's fresh id; this
    installation starts with the merge gate on and cannot read the engine back. The engine
    refuses its start as a duplicate: that is not taken as recovery, so nothing is admitted on
    today's markers and the entry stays open. Once the engine reads back, the retry admits the
    same id, as the run the engine kept has it, and sends no further start."""
    api, starts, kernel = unreadable
    withdrawn_item(api, "fd-guess")
    entry(api, "fd-guess", 1.0)
    starts.started.append((WS, "fd-guess-v2", "medium"))
    starts.tables["fd-guess-v2"] = starts.tables["fd-guess"]
    starts.marked["fd-guess-v2"] = {"merge_gate": False}
    starts.markers["merge_gate"] = True
    refused = admit_entry(api, "fd-guess")
    assert refused.status == 409, refused.body
    assert refused.body["reason_code"] == "unreadable_start"
    assert states(api, "fd-guess") == {"fd-guess": "open"}
    assert "fd-guess-v2" not in item_ids(api)
    object.__setattr__(kernel, "started", starts.started_with)
    reply = admit_entry(api, "fd-guess")
    assert reply.status == 201, reply.body
    assert reply.body["item"]["id"] == "fd-guess-v2"
    assert reply.body["entry"]["item_id"] == "fd-guess-v2"
    assert [s[1] for s in starts.started].count("fd-guess-v2") == 1
    assert not any(s[1] == "fd-guess-v3" for s in starts.started)
    with api.db() as conn:
        row = conn.execute(
            "SELECT markers FROM sortyard.item_pin WHERE item_id = 'fd-guess-v2'"
        ).fetchone()
    assert row is not None and row[0] == {"merge_gate": False}


@requires_postgres
def test_case_3_a_retry_recovers_the_busy_skipped_id_it_started_not_the_freed_one(
    losing: tuple[Api, LosingStarts],
) -> None:
    """sy-admission-first-start-recovery CASE 3: `-v2` is busy, so `-v3` is chosen; the engine
    takes its start and the answer is lost; the retry's read of the engine's history times out;
    `-v2` frees, and `-v3` is busy for a moment. The next retry waits for `-v3`, recovers it
    (its reservation, pin and run) and sends no start at all: not `-v2`, not `-v3` again."""
    api, starts = losing
    withdrawn_item(api, "fd-busy")
    entry(api, "fd-busy", 1.0)
    before = len(starts.sent)
    with psycopg.connect(api.conninfo) as other:
        other.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"admit:{WS}:fd-busy-v2"])
        starts.lose = True
        lost = admit_entry(api, "fd-busy")
        assert lost.status == 503, lost.body
        assert starts.sent[before:] == ["fd-busy-v3"]
        starts.reads_lost = 1  # the retry's history read times out
        unread = admit_entry(api, "fd-busy")
        other.rollback()  # -v2 frees
    assert unread.status == 503, unread.body
    assert starts.sent[before:] == ["fd-busy-v3"]  # nothing started while the run could not be read
    assert states(api, "fd-busy") == {"fd-busy": "open"}
    assert "fd-busy-v3" not in item_ids(api)
    answers: list[Any] = []
    with psycopg.connect(api.conninfo) as other:  # -v3 busy for a moment: waited for
        other.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"admit:{WS}:fd-busy-v3"])
        retry = threading.Thread(target=lambda: answers.append(admit_entry(api, "fd-busy")))
        retry.start()
        time.sleep(0.5)
        other.rollback()
        retry.join(30)
    (reply,) = answers
    assert reply.status == 201, reply.body
    assert reply.body["item"]["id"] == "fd-busy-v3"
    assert reply.body["entry"]["item_id"] == "fd-busy-v3"
    assert starts.sent[before:] == ["fd-busy-v3"]  # the kept run, recovered: no new start
    assert "fd-busy-v2" not in item_ids(api)
    again = admit_entry(api, "fd-busy")
    assert again.status == 200 and again.body["entry"]["item_id"] == "fd-busy-v3"


# --- the backlog refuses entries no lane can take (sy-backlog-refuses-unpickable) ------------

#: A lane whose runners are platform and local-agent (its capability file's `runners`).
TWO_RUNNERS = capabilities.load(
    'runners = ["platform", "local-agent"]\n' + capabilities.example_text()
)


@pytest.fixture
def two_runners() -> Iterator[Api]:
    lanes = {TWO_RUNNERS.name: TWO_RUNNERS}
    yield from running_api(kernel=handlers.Kernel(lanes, FakeStarts()))


def entry_body(eid: str, spec: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {
        "id": eid,
        "project_id": "proj-b",
        "title": f"Entry {eid}",
        "spec": spec,
        "lane": TWO_RUNNERS.name,
        "repository": "example/app",
        **fields,
    }


@requires_postgres
def test_case_1_an_entry_without_a_runner_takes_the_lanes_default(two_runners: Api) -> None:
    unflagged = {k: v for k, v in SPEC.items() if k != "runner"}
    # sy-runner-defaults-from-lane: no runner is the lane's default (platform here), a warning.
    taken = two_runners.ws("POST", "/backlog", "operator", entry_body("un-none", unflagged))
    assert taken.status == 201, taken.body
    assert taken.body["admittable"] is True, taken.body
    assert "no-runner: took the lane default platform" in taken.body["warnings"], taken.body
    asked_spec = {**SPEC, "runner": "ask"}
    # A runner the lane does not run is refused too, by POST and by PATCH.
    asked = two_runners.ws("POST", "/backlog", "operator", entry_body("un-ask", asked_spec))
    assert asked.status == 422 and "spec.runner" in asked.body["detail"], asked.body
    made = two_runners.ws("POST", "/backlog", "operator", entry_body("un-patch", SPEC))
    assert made.status == 201, made.body
    patched = two_runners.ws("PATCH", "/backlog/un-patch", "operator", {"spec": unflagged})
    assert patched.status == 200, patched.body
    unrun = two_runners.ws("PATCH", "/backlog/un-patch", "operator", {"spec": asked_spec})
    assert unrun.status == 422 and "spec.runner 'ask'" in unrun.body["detail"], unrun.body
    # An entry explicitly parked is accepted, and reads as not admittable.
    parked = {**unflagged, "parked": "waiting for the lead's design"}
    kept = two_runners.ws("POST", "/backlog", "operator", entry_body("un-parked", parked))
    assert kept.status == 201, kept.body
    assert kept.body["admittable"] is False
    assert {r["reason"] for r in kept.body["admittable_reasons"]} == {"parked"}


@requires_postgres
def test_case_2_an_entry_with_a_runner_the_lane_runs_is_admittable(two_runners: Api) -> None:
    made = two_runners.ws("POST", "/backlog", "operator", entry_body("un-platform", SPEC))
    assert made.status == 201, made.body
    assert made.body["admittable"] is True
    assert "admittable_reasons" not in made.body
    read = two_runners.ws("GET", "/backlog/un-platform", "operator")
    assert read.status == 200 and read.body["admittable"] is True, read.body


@requires_postgres
def test_case_3_an_entry_blocked_by_an_unmerged_item_is_not_admittable(two_runners: Api) -> None:
    # The blocker is an item, admitted from its entry, that has not merged.
    assert (
        two_runners.ws("POST", "/backlog", "operator", entry_body("un-blocker", SPEC)).status == 201
    )
    admitted = two_runners.ws("POST", "/backlog/un-blocker/admit", "operator", {})
    assert admitted.status == 201, admitted.body
    body = entry_body("un-blocked", SPEC, blocked_by=["un-blocker"])
    assert two_runners.ws("POST", "/backlog", "operator", body).status == 201
    read = two_runners.ws("GET", "/backlog/un-blocked", "operator")
    assert read.status == 200, read.body
    assert read.body["admittable"] is False
    reasons = read.body["admittable_reasons"]
    assert [r["reason"] for r in reasons] == ["blocked_by"], reasons
    assert "un-blocker" in reasons[0]["detail"]
    merge(two_runners, "un-blocker")
    again = two_runners.ws("GET", "/backlog/un-blocked", "operator")
    assert again.body["admittable"] is True, again.body


@requires_postgres
def test_a_refused_admission_reads_as_not_admittable_until_the_entry_changes(api: Api) -> None:
    entry(api, "un-refused", 1.0, repository="example/undeclared")
    assert [a.status for a in make(api).run_once()] == [422]
    read = api.ws("GET", "/backlog/un-refused", "operator")
    assert read.body["admittable"] is False
    assert [r["reason"] for r in read.body["admittable_reasons"]] == ["refusal"], read.body


@requires_postgres
def test_the_backlog_takes_only_the_runners_the_feeder_takes_on_that_lane(api: Api) -> None:
    """runner-check-disagrees-with-feeder: an ask on a lane that does not list it, and any entry
    on a lane with no capability file here, are refused as a missing runner is."""
    ask = {**SPEC, "runner": "ask"}
    refused = api.ws("POST", "/backlog", "operator", entry_body("un-ask-default", ask))
    assert refused.status == 422, refused.body
    assert refused.body["detail"] == (
        "spec.runner 'ask' is not run here; this lane runs platform, local-agent"
    )
    nowhere = entry_body("un-nowhere", SPEC, lane="no-such-lane")
    unknown = api.ws("POST", "/backlog", "operator", nowhere)
    assert unknown.status == 422 and "spec.runner" in unknown.body["detail"], unknown.body
    assert "no-such-lane" in unknown.body["detail"]
    made = api.ws("POST", "/backlog", "operator", entry_body("un-moved", SPEC))
    assert made.status == 201 and made.body["admittable"] is True, made.body
    moved = api.ws("PATCH", "/backlog/un-moved", "operator", {"lane": "no-such-lane"})
    assert moved.status == 422, moved.body
    # A local-agent entry is accepted on a lane that runs it, and reads as one no feeder admits.
    local = api.ws(
        "POST", "/backlog", "operator", entry_body("un-local", {**SPEC, "runner": "local-agent"})
    )
    assert local.status == 201, local.body
    assert local.body["admittable"] is False
    assert [r["reason"] for r in local.body["admittable_reasons"]] == ["runner"]
    # The feeder takes asks exactly where the lane's file lists them.
    with pytest.raises(ValueError, match="take-asks"):
        feeder.load_fed(FILE + "take-asks = true\n", {LANE.name: LANE})
    asking = capabilities.load('runners = ["platform", "ask"]\n' + capabilities.example_text())
    with pytest.raises(ValueError, match="take-asks"):
        feeder.load_fed(FILE, {asking.name: asking})
    (fed,) = feeder.load_fed(FILE + "take-asks = true\n", {asking.name: asking})
    assert feeder.fed_runners(fed) == ("platform", "ask")


@pytest.fixture
def asking() -> Iterator[Api]:
    lane = capabilities.load('runners = ["platform", "ask"]\n' + capabilities.example_text())
    yield from running_api(kernel=handlers.Kernel({lane.name: lane}, FakeStarts()))


@requires_postgres
def test_an_ask_on_a_lane_that_takes_asks_is_accepted(asking: Api) -> None:
    ask = {"outcome": "a person wants it", "runner": "ask"}
    made = asking.ws("POST", "/backlog", "operator", entry_body("un-ask", ask))
    assert made.status == 201, made.body
    assert made.body["admittable"] is True, made.body


@requires_postgres
def test_the_feeder_never_admits_a_parked_entry(api: Api) -> None:
    """feeder-admits-parked-entries: parked as the API parks it (true or a reason)."""
    entry(api, "un-park-reason", 1.0, {**SPEC, "parked": "waiting for the lead"})
    entry(api, "un-park-true", 2.0, {**SPEC, "parked": True})
    entry(api, "un-park-held", 3.0, {**SPEC, "held": True})
    entry(api, "un-park-blank", 4.0, {**SPEC, "parked": " \t"})  # no reason: not parked
    entry(api, "un-park-false", 5.0, {**SPEC, "parked": False})
    for eid in ("un-park-reason", "un-park-true", "un-park-held"):
        read = api.ws("GET", f"/backlog/{eid}", "operator")
        assert [r["reason"] for r in read.body["admittable_reasons"]] == ["parked"], read.body
    for eid in ("un-park-blank", "un-park-false"):
        assert api.ws("GET", f"/backlog/{eid}", "operator").body["admittable"] is True
    done = make(api).run_once()
    assert sorted(a.entry for a in done) == ["un-park-blank", "un-park-false"]


@requires_postgres
def test_a_confined_reader_learns_nothing_of_a_blocker_in_another_project(api: Api) -> None:
    """cross-project-blocker-status: a token confined to proj-b reads an entry blocked by
    items of proj-a the same whether they merged or not; a workspace-wide one sees the truth."""
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    for item in ("xp-merged", "xp-open"):
        ledger.create_item(tenant=WS, item=item, project="proj-a", title=item)
    merge(api, "xp-merged")
    entry(api, "un-xp-merged", 1.0, blocked_by=["xp-merged"])
    entry(api, "un-xp-open", 2.0, blocked_by=["xp-open"])
    entry(api, "un-xp-missing", 3.0, blocked_by=["xp-missing"])
    api.insert(
        "role_binding",
        {
            **role_binding("rb-xp", "operator", "op-operator", "operator"),
            "scope": {"kind": "project", "ref": "proj-b"},
        },
    )
    with api.db() as conn:
        confined = auth.issue_operator_token(conn, "rb-xp", on_behalf_of="test-operator").token

    def reasons(eid: str, token: str | None = None) -> Any:
        read = api.call(
            "GET",
            f"/v1/workspaces/{WS}/backlog/{eid}",
            "operator" if token is None else None,
            token=token,
        )
        assert read.status == 200, read.body
        return read.body.get("admittable_reasons")

    seen = [reasons(eid, confined) for eid in ("un-xp-merged", "un-xp-open", "un-xp-missing")]
    shapes = [[{**r, "detail": r["detail"].rsplit(":", 1)[0]} for r in each] for each in seen]
    assert shapes[0] == shapes[1] == shapes[2], seen
    assert [r["reason"] for r in seen[0]] == ["blocked_by"]
    assert reasons("un-xp-merged") is None, "a workspace-wide reader sees it merged"
    assert [r["reason"] for r in reasons("un-xp-open")] == ["blocked_by"]


@requires_postgres
def test_a_refusal_recorded_for_what_admission_now_only_warns_of_no_longer_stands(
    api: Api,
) -> None:
    """sy-admission-checks-warn: an entry refused before the change only for kinds admission
    now warns of (no-out-of-scope, malformed-acceptance, ...) is taken again at once, unchanged;
    a refusal naming a kind admission still refuses stands its six hours."""
    entry(api, "fd-warned", 1.0)
    entry(api, "fd-mixed", 2.0)
    entry(api, "fd-unkinded", 3.0)
    # Refused under the old check for a missing display name, the entry naming a test file
    # (now an unnamed-acceptance warning); one naming no test file is still refused for it.
    entry(api, "fd-unnamed", 4.0, {**SPEC, "acceptance": [{"test": "tests/test_feeder.py"}]})
    entry(api, "fd-untested", 5.0, {**SPEC, "acceptance": [{"name": "it is fed"}]})
    legacy = "no-acceptance-test: the spec names no acceptance test (each is {test, name})"
    reasons = {
        "fd-unnamed": legacy,
        "fd-untested": legacy,
        "fd-warned": "no-out-of-scope: a platform spec must state what it will not do; "
        "no-named-cases: a platform spec must name its cases; an open-ended spec (a guard"
        " with no finite list of cases, like D2) is refused; malformed-acceptance: x",
        "fd-mixed": "no-out-of-scope: a platform spec must state what it will not do; "
        "unknown-lane: no lane 'x'",
        "fd-unkinded": "no reason given",
    }
    with api.db() as conn:
        for entry_id, reason in reasons.items():
            conn.execute(
                "INSERT INTO sortyard.backlog_admit_refusal"
                " (workspace_id, entry_id, entry_updated_at, status, reason)"
                " SELECT workspace_id, id, updated_at, 422, %s FROM sortyard.backlog_entry"
                " WHERE id = %s",
                (reason, entry_id),
            )
    shown = {
        entry_id: api.ws("GET", f"/backlog/{entry_id}", "viewer").body["admittable"]
        for entry_id in reasons
    }
    assert shown == {
        "fd-warned": True,
        "fd-mixed": False,
        "fd-unkinded": False,
        "fd-unnamed": True,
        "fd-untested": False,
    }, shown
    taken = [(a.entry, a.status) for a in make(api).run_once()]
    assert taken == [("fd-warned", 201), ("fd-unnamed", 201)], taken
    assert states(api, "fd-mixed", "fd-unkinded", "fd-untested") == dict.fromkeys(
        ("fd-mixed", "fd-unkinded", "fd-untested"), "open"
    )
