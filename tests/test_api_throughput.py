"""Acceptance (sy-api-throughput, owner intent I96): a project's throughput through the API.

getItemThroughput (GET /v1/workspaces/{workspace_id}/item-throughput?project_id=&days=) is
called over HTTP against the API service and a real Postgres; the items' stays are recorded
through the ledger's one record step, as the item workflow records them, dated in the past.
Every number is computed on the call: nothing is stored.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Any

import psycopg
import pytest

from sortyard.api import auth
from sortyard.kernel.ledger import Ledger
from sortyard.kernel.states import StateTable, load
from tests.api_harness import WS, Api, role_binding, running_api
from tests.pg import requires_postgres

TABLE: StateTable = load(
    resources.files("sortyard.kernel").joinpath("item_states.toml").read_text()
)


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


class Items:
    """Items of the API's workspace, with their stays recorded as the workflow records them."""

    def __init__(self, api: Api) -> None:
        self.ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
        self.last: dict[str, tuple[int, str]] = {}

    def item(self, item: str, project: str, *stays: tuple[str, datetime]) -> None:
        self.ledger.create_item(tenant=WS, item=item, project=project, title=f"Item {item}")
        for state, at in stays:
            self.enter(item, state, at)

    def enter(self, item: str, state: str, at: datetime, table: StateTable = TABLE) -> None:
        sequence, before = self.last.get(item, (0, ""))
        declared = table.state(state)
        self.ledger.record(
            {
                "item": item,
                "tenant": WS,
                "sequence": sequence + 1,
                "state": state,
                "state_kind": declared.kind,
                "lifecycle": declared.lifecycle,
                "owner": declared.owner,
                "limit": declared.limit.text if declared.limit else None,
                "reason": declared.reason,
                "entered_at": at.isoformat(),
                "from_state": before or None,
                "from_kind": table.state(before).kind if before else None,
                "cause": "outcome" if before else "start",
            }
        )
        self.last[item] = (sequence + 1, state)


def midnight() -> datetime:
    """Today's start, UTC."""
    today = datetime.now(UTC).date()
    return datetime(today.year, today.month, today.day, tzinfo=UTC)


def window_dates(body: Any) -> list[str]:
    """The UTC days the response's own cutoff (computed_at) puts in its window, oldest first:
    read from the response, never from a second clock read that may fall past midnight."""
    today = datetime.fromisoformat(body["computed_at"]).astimezone(UTC).date()
    return [(today - timedelta(days=n)).isoformat() for n in range(body["days"] - 1, -1, -1)]


def same_day(body: Any, seeded: datetime) -> None:
    """Skips a seeded case whose fixture was dated on one UTC day and called on the next (the
    test crossed midnight between them): its days no longer line up with the window's."""
    if datetime.fromisoformat(body["computed_at"]).astimezone(UTC).date() != seeded.date():
        pytest.skip("the test crossed UTC midnight between seeding and the call")


def throughput(api: Api, query: str, role: str = "viewer") -> Any:
    return api.ws("GET", f"/item-throughput?{query}", role)


@requires_postgres
def test_case_1_each_day_counts_merges_withdrawals_escalations_and_merge_hours(api: Api) -> None:
    """CASE 1: three days, two merges on day 1 (2 h and 6 h from admission), one withdrawal on
    day 2, one escalation on day 3."""
    day3 = midnight()
    day2, day1 = day3 - timedelta(days=1), day3 - timedelta(days=2)
    items = Items(api)
    items.item(
        "m-2h",
        "proj-a",
        ("admitted", day1 + timedelta(hours=10)),
        ("building", day1 + timedelta(hours=10, minutes=30)),
        ("merged", day1 + timedelta(hours=12)),
    )
    items.item(
        "m-6h",
        "proj-a",
        ("admitted", day1 + timedelta(hours=6)),
        ("merged", day1 + timedelta(hours=12)),
    )
    items.item(
        "w",
        "proj-a",
        ("admitted", day2 + timedelta(hours=1)),
        ("withdrawn", day2 + timedelta(hours=5)),
    )
    items.item("e", "proj-a", ("admitted", day2 + timedelta(hours=20)), ("escalated", day3))

    reply = throughput(api, "project_id=proj-a&days=3")
    assert reply.status == 200, reply.body
    body = reply.body
    same_day(body, day3)
    assert (body["project_id"], body["days"]) == ("proj-a", 3)
    daily = body["daily"]
    assert [d["date"] for d in daily] == [day.date().isoformat() for day in (day1, day2, day3)]
    assert [d["merged"] for d in daily] == [2, 0, 0]
    assert [d["withdrawn"] for d in daily] == [0, 1, 0]
    assert [d["escalations"] for d in daily] == [0, 0, 1]
    # The median of 2 h and 6 h is their mean; p90 is nearest-rank: rank ceil(0.9 * 2) = 2.
    assert (daily[0]["merge_hours_median"], daily[0]["merge_hours_p90"]) == (4, 6)
    assert [(d["merge_hours_median"], d["merge_hours_p90"]) for d in daily[1:]] == [
        (None, None),
        (None, None),
    ]
    # Nothing is stored: a stay recorded after the call is counted by the next one.
    items.item(
        "m-late",
        "proj-a",
        ("admitted", day1 + timedelta(hours=1)),
        ("merged", day1 + timedelta(hours=23)),
    )
    again = throughput(api, "project_id=proj-a&days=3").body["daily"][0]
    assert (again["merged"], again["merge_hours_median"], again["merge_hours_p90"]) == (3, 6, 22)


@requires_postgres
def test_case_2_hours_per_state_count_only_the_time_inside_the_window(api: Api) -> None:
    """CASE 2: a stay that began before the window counts from its start; an open stay counts to
    now; a stay wholly before the window counts nothing."""
    start = midnight() - timedelta(days=1)  # days=2: yesterday and today
    items = Items(api)
    items.item(
        "x",
        "proj-h",
        ("admitted", start - timedelta(days=1)),  # 3 h of it inside the window
        ("building", start + timedelta(hours=3)),  # 1 h
        ("checking", start + timedelta(hours=4)),  # open: to now
    )
    items.item(
        "y",
        "proj-h",
        ("admitted", start - timedelta(days=3)),
        ("building", start - timedelta(days=2)),
        ("merged", start - timedelta(hours=1)),  # left building before the window
    )

    body = throughput(api, "project_id=proj-h&days=2").body
    same_day(body, start + timedelta(days=1))
    assert body["window_start"] == start.isoformat()
    now = datetime.fromisoformat(body["computed_at"])
    open_hours = (now - (start + timedelta(hours=4))).total_seconds() / 3600
    hours = body["hours_by_state"]
    assert set(hours) == {"admitted", "building", "checking"}
    assert (hours["admitted"], hours["building"]) == (3, 1)
    assert hours["checking"] == pytest.approx(open_hours, abs=0.001)


@requires_postgres
def test_case_3_the_oldest_open_item_of_each_state_kind_with_its_age(api: Api) -> None:
    """CASE 3: per state kind, the open item longest in its state, named with its age; a kind
    with no open item is absent."""
    now = datetime.now(UTC)
    items = Items(api)
    items.item("q-old", "proj-o", ("admitted", now - timedelta(hours=5)))
    items.item("q-new", "proj-o", ("admitted", now - timedelta(hours=2)))
    items.item(
        "work",
        "proj-o",
        ("admitted", now - timedelta(hours=9)),
        ("building", now - timedelta(hours=1)),
    )
    items.item(
        "done", "proj-o", ("admitted", now - timedelta(days=9)), ("merged", now - timedelta(days=8))
    )

    oldest = throughput(api, "project_id=proj-o&days=1").body["oldest_open"]
    assert set(oldest) == {"queue", "work"}  # no need, decision; terminal is never open
    assert (oldest["queue"]["item_id"], oldest["queue"]["state"]) == ("q-old", "admitted")
    assert 5 * 3600 <= oldest["queue"]["age_seconds"] < 5 * 3600 + 60
    assert (oldest["work"]["item_id"], oldest["work"]["state"]) == ("work", "building")
    assert 3600 <= oldest["work"]["age_seconds"] < 3600 + 60


@requires_postgres
def test_case_4_another_projects_items_and_tokens_stay_out(api: Api) -> None:
    """CASE 4: project Q's items are never counted for P, and a token confined to Q is refused
    P's throughput as P's other reads refuse it."""
    day = midnight()
    items = Items(api)
    items.item("p-1", "proj-a", ("admitted", day - timedelta(hours=1)), ("merged", day))
    items.item("q-1", "proj-b", ("admitted", day - timedelta(hours=3)), ("merged", day))
    items.item("q-2", "proj-b", ("admitted", day - timedelta(hours=2)), ("escalated", day))

    p = throughput(api, "project_id=proj-a&days=1").body
    same_day(p, day)
    assert (p["daily"][0]["merged"], p["daily"][0]["escalations"]) == (1, 0)
    assert p["daily"][0]["merge_hours_median"] == 1
    assert "need" not in p["oldest_open"]
    assert set(p["hours_by_state"]) <= {"admitted"}
    q = throughput(api, "project_id=proj-b&days=1").body
    assert (q["daily"][0]["merged"], q["daily"][0]["escalations"]) == (1, 1)
    assert q["oldest_open"]["need"]["item_id"] == "q-2"

    # A viewer confined to proj-b.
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
    rb = role_binding("rb-b-viewer", "operator", "op-b-viewer", "viewer")
    rb["scope"] = {"kind": "project", "ref": "proj-b"}
    api.insert("role_binding", rb)
    with api.db() as conn:
        token = auth.issue_operator_token(conn, rb["id"], on_behalf_of="test-operator").token
    path = f"/v1/workspaces/{WS}/item-throughput?days=1&project_id="
    own = api.call("GET", path + "proj-b", token=token)
    assert own.status == 200 and own.body["daily"][0]["merged"] == 1
    refused = api.call("GET", path + "proj-a", token=token)
    other_read = api.call("GET", f"/v1/workspaces/{WS}/projects/proj-a/items", token=token)
    assert refused.status == other_read.status == 403
    assert refused.body["reason_code"] == other_read.body["reason_code"] == "project_scope"
    # A role outside the operation's (filer) is refused too.
    assert throughput(api, "project_id=proj-a&days=1", "filer").status == 403


@requires_postgres
def test_case_5_bad_days_or_no_project_is_400_and_an_empty_day_reads_zeros(api: Api) -> None:
    """CASE 5: days outside 1..90 or a missing project_id gets 400; a day with nothing in it is
    present with zeros and no percentiles."""
    for query in (
        "project_id=proj-a&days=0",
        "project_id=proj-a&days=91",
        "project_id=proj-a&days=-1",
        "project_id=proj-a&days=two",
        "days=3",
        "project_id=&days=3",
        "project_id=proj-a&days=",
        "project_id=proj-a&days",
        "project_id=proj-a&days=+3",
    ):
        assert throughput(api, query).status == 400, query
    assert throughput(api, "project_id=proj-a&days=90").status == 200
    assert throughput(api, "project_id=proj-a&days=1").status == 200

    body = throughput(api, "project_id=proj-empty&days=4").body
    assert [d["date"] for d in body["daily"]] == window_dates(body)
    assert len(body["daily"]) == 4
    assert body["window_start"] == body["daily"][0]["date"] + "T00:00:00+00:00"
    for d in body["daily"]:
        assert d == {
            "date": d["date"],
            "merged": 0,
            "withdrawn": 0,
            "escalations": 0,
            "merge_hours_median": None,
            "merge_hours_p90": None,
        }
    assert (body["hours_by_state"], body["oldest_open"]) == ({}, {})


@requires_postgres
def test_case_5_window_figures_over_all_merges_in_the_window(api: Api) -> None:
    """CASE 5 (sy-console-view-throughput): `window` gives the merged count and the median
    and p90 hours over all merges in the window, not a combination of daily medians: merges
    of 2 h and 6 h on day 1 and 10 h on day 2 give merged 3, median 6 h, p90 10 h with
    days=2; an empty window gives merged 0 and no percentiles."""
    day2 = midnight()
    day1 = day2 - timedelta(days=1)
    items = Items(api)
    items.item("w-2h", "proj-w", ("admitted", day1 + timedelta(hours=1)))
    items.enter("w-2h", "merged", day1 + timedelta(hours=3))
    items.item("w-6h", "proj-w", ("admitted", day1 + timedelta(hours=2)))
    items.enter("w-6h", "merged", day1 + timedelta(hours=8))
    # Admitted on day 1, merged on day 2: counted on the day it merged.
    items.item("w-10h", "proj-w", ("admitted", day1 + timedelta(hours=14)))
    items.enter("w-10h", "merged", day2)

    body = throughput(api, "project_id=proj-w&days=2").body
    same_day(body, day2)
    assert body["window"] == {"merged": 3, "merge_hours_median": 6, "merge_hours_p90": 10}
    # The daily figures differ: a median of the daily medians (4 and 10) would read 7.
    assert [(d["merged"], d["merge_hours_median"]) for d in body["daily"]] == [(2, 4), (1, 10)]
    # The window is cut by `days`: with days=1 only day 2's merge is in it.
    today = throughput(api, "project_id=proj-w&days=1").body
    same_day(today, day2)
    assert today["window"] == {"merged": 1, "merge_hours_median": 10, "merge_hours_p90": 10}

    empty = throughput(api, "project_id=proj-empty&days=7").body["window"]
    assert empty == {"merged": 0, "merge_hours_median": None, "merge_hours_p90": None}


#: A table a project adopts: its merge state is `landed` and its withdraw decision leads to a
#: terminal state named `abandoned` (no state is named merged or withdrawn).
ADOPTED: StateTable = load(
    resources.files("sortyard.kernel")
    .joinpath("item_states.toml")
    .read_text()
    .replace('lifecycle = "merged"', "lifecycle = @merged@")
    .replace('"merged"', '"landed"')
    .replace("lifecycle = @merged@", 'lifecycle = "merged"')
    .replace("[states.merged]", "[states.landed]")
    .replace('withdraw = "withdrawn"', 'withdraw = "abandoned"')
    .replace("[states.withdrawn]", "[states.abandoned]")
)


@requires_postgres
def test_case_1_an_adopted_tables_merges_and_withdrawals_are_counted(api: Api) -> None:
    """CASE 1 on a table the project adopted: a merge is a stay in one of the item's pinned
    merged states, and a withdrawal is any other terminal stay, whatever the table names them."""
    assert "landed" in ADOPTED.states and "abandoned" in ADOPTED.states
    assert ADOPTED.state("landed").lifecycle == "merged"
    assert ADOPTED.state("abandoned").kind == "terminal"
    day = midnight()
    items = Items(api)
    for item, end in (("l-1", "landed"), ("a-1", "abandoned")):
        items.ledger.create_item(tenant=WS, item=item, project="proj-t", title=item)
        with api.db() as conn:
            conn.execute(
                "INSERT INTO sortyard.item_spec (workspace_id, item_id, lane, repository, base,"
                " needs, spec, merged_states) VALUES (%s, %s, 'example', 'o/r', 'main', '[]',"
                " '{}', %s)",
                (WS, item, ["landed"]),
            )
        items.enter(item, "admitted", day - timedelta(hours=3), ADOPTED)
        items.enter(item, end, day, ADOPTED)

    body = throughput(api, "project_id=proj-t&days=1").body
    same_day(body, day)
    (today,) = body["daily"]
    assert (today["merged"], today["withdrawn"]) == (1, 1)
    assert (today["merge_hours_median"], today["merge_hours_p90"]) == (3, 3)
    # Which of the two was counted as merged is said by item: no state name says it.
    assert body["ended"] == [
        {"item_id": "a-1", "merged": False},
        {"item_id": "l-1", "merged": True},
    ]


@pytest.fixture
def new_york_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[Api]:
    """The API service with every database session in New York's time zone (libpq's PGTZ)."""
    monkeypatch.setenv("PGTZ", "America/New_York")
    yield from running_api()


@requires_postgres
def test_case_1_merge_hours_are_elapsed_time_whatever_the_session_time_zone(
    new_york_api: Api,
) -> None:
    """CASE 1's hours from admission to merge are elapsed time: across New York's fall-back
    (2026-11-01, 06:00 UTC), an admission at 01:50 EDT and a merge at 01:10 EST are 20 minutes
    apart, also when the database's sessions run in that zone."""
    api = new_york_api
    with api.db() as conn:
        (zone,) = conn.execute("SHOW timezone").fetchone()  # type: ignore[misc]
    assert zone == "America/New_York"
    admitted = datetime(2026, 11, 1, 5, 50, tzinfo=UTC)  # 01:50 EDT
    merged = datetime(2026, 11, 1, 6, 10, tzinfo=UTC)  # 01:10 EST
    items = Items(api)
    items.item("dst", "proj-z", ("admitted", admitted), ("merged", merged))

    body = throughput(api, "project_id=proj-z&days=90").body
    (day,) = [d for d in body["daily"] if d["date"] == "2026-11-01"]
    assert day["merged"] == 1
    assert (day["merge_hours_median"], day["merge_hours_p90"]) == (0.3333, 0.3333)


@requires_postgres
def test_one_cutoff_nothing_entered_after_computed_at_is_counted(api: Api) -> None:
    """The response is computed at one instant, its computed_at: a stay entered after it (a
    transition committed while the response is read) is not counted in the day's totals, and
    the stay it leaves is still the oldest open one of its kind."""
    now = datetime.now(UTC)
    items = Items(api)
    items.item(
        "late",
        "proj-c",
        ("admitted", now - timedelta(hours=2)),
        ("merged", now + timedelta(minutes=30)),
    )
    items.item("esc", "proj-c", ("admitted", now - timedelta(hours=1)))
    items.enter("esc", "escalated", now + timedelta(minutes=30))

    body = throughput(api, "project_id=proj-c&days=2").body
    computed = datetime.fromisoformat(body["computed_at"])
    assert computed < now + timedelta(minutes=30)
    assert [(d["merged"], d["withdrawn"], d["escalations"]) for d in body["daily"]] == [
        (0, 0, 0),
        (0, 0, 0),
    ]
    oldest = body["oldest_open"]
    assert set(oldest) == {"queue"}
    assert (oldest["queue"]["item_id"], oldest["queue"]["state"]) == ("late", "admitted")
    assert datetime.fromisoformat(oldest["queue"]["entered_at"]) == now - timedelta(hours=2)
