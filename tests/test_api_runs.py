"""Acceptance (sy-api-runs): listRuns lists the stays of one project's items, newest first.

Through the real API service on a real Postgres: items and their stays are recorded through
the kernel's ledger as an item's workflow records them, and every read is an HTTP request.
Project P is proj-b, project Q is proj-a (the project the seeded agent tokens are confined to).
"""

from __future__ import annotations

import functools
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from tests.api_harness import WS, Api, running_api
from tests.pg import requires_postgres
from tests.verify_table import verify_table

P, Q = "proj-b", "proj-a"
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
FIELDS = {
    "item_id",
    "title",
    "sequence",
    "state",
    "state_kind",
    "owner",
    "dispatch",
    "attempt",
    "entered_at",
    "left_at",
    "deadline",
}
# What a reviewer wrote on a finding: a stay's detail holds it, and listRuns never serves it.
FINDING_KEY = "reviewer-key-7f3a"
FINDING_TEXT = "The reviewer wrote that the token leaks in handler zq81"


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def ledger(api: Api) -> Any:
    from sortyard.kernel.ledger import Ledger

    return Ledger(functools.partial(psycopg.connect, api.conninfo))


def record(
    books: Any, item: str, stays: list[tuple[str, int | None, dict[str, Any]]], hour: int
) -> None:
    """Record `item`'s stays, an hour apart from START + `hour`: (state, dispatch, detail)."""
    came_from: str | None = None
    for sequence, (state, dispatch, detail) in enumerate(stays, 1):
        declared = verify_table().state(state)
        entered = START + timedelta(hours=hour + sequence)
        transition: dict[str, Any] = {
            "item": item,
            "tenant": WS,
            "sequence": sequence,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": entered.isoformat(),
            "from_state": came_from,
            "from_kind": None if came_from is None else verify_table().state(came_from).kind,
            "cause": "start" if sequence == 1 else "outcome",
            "detail": detail,
        }
        if dispatch is not None:
            transition |= {
                "dispatch": dispatch,
                "attempt": 1,
                "action": {"building": "build", "reviewing": "review"}.get(state, "build"),
                "deadline": (entered + timedelta(minutes=30)).isoformat(),
            }
        books.record(transition)
        came_from = state


def seed(api: Api) -> None:
    """In P: BUILD (admitted, building: open) and DONE (admitted, building, reviewing with a
    reviewer's finding on it, merged). In Q: ELSE (admitted, building)."""
    books = ledger(api)
    books.create_item(tenant=WS, item="BUILD", project=P, title="Being built")
    books.create_item(tenant=WS, item="DONE", project=P, title="Merged")
    books.create_item(tenant=WS, item="ELSE", project=Q, title="Another project")
    reviewed = {
        "verdict": "changes",
        "findings": [{"kind": "security", "key": FINDING_KEY, "text": FINDING_TEXT}],
        "answers": {"codes": "f"},
        "reason": FINDING_TEXT,
    }
    record(
        books,
        "DONE",
        [
            ("admitted", None, {}),
            ("building", 2, {"branch": "sortyard/done"}),
            ("reviewing", 3, reviewed),
            ("merged", None, {"reason": FINDING_TEXT}),
        ],
        0,
    )
    record(books, "BUILD", [("admitted", None, {}), ("building", 2, {})], 10)
    record(books, "ELSE", [("admitted", None, {}), ("building", 2, {})], 20)


def runs(api: Api, query: str, role: str = "viewer") -> list[dict[str, Any]]:
    reply = api.ws("GET", f"/runs?{query}", role)
    assert reply.status == 200, reply.body
    return list(reply.body["items"])


@requires_postgres
def test_case_1_one_projects_stays_newest_first(api: Api) -> None:
    seed(api)
    listed = runs(api, f"project_id={P}")
    assert [(r["item_id"], r["sequence"]) for r in listed] == [
        ("BUILD", 2),
        ("BUILD", 1),
        ("DONE", 4),
        ("DONE", 3),
        ("DONE", 2),
        ("DONE", 1),
    ]
    assert all(set(r) == FIELDS for r in listed)
    assert {r["item_id"]: r["title"] for r in listed} == {"BUILD": "Being built", "DONE": "Merged"}
    building = listed[0]
    assert (building["state"], building["state_kind"], building["owner"]) == (
        "building",
        "work",
        "executor",
    )
    assert (building["dispatch"], building["attempt"]) == (2, 1)
    assert building["entered_at"] == (START + timedelta(hours=12)).isoformat()
    assert building["left_at"] is None and building["deadline"] is not None
    assert listed[1]["left_at"] == building["entered_at"]
    # Q's stays never appear in P's list, and Q lists only its own.
    assert "ELSE" not in {r["item_id"] for r in listed}
    assert {r["item_id"] for r in runs(api, f"project_id={Q}")} == {"ELSE"}


@requires_postgres
def test_case_2_open_state_and_since_keep_some_stays(api: Api) -> None:
    seed(api)
    opened = runs(api, f"project_id={P}&open=true")
    assert opened and all(r["left_at"] is None for r in opened)
    # The building item's current stay; a terminal stay is never left, so the merged item's
    # last stay has no left_at either (open is defined by left_at alone).
    assert [(r["item_id"], r["sequence"]) for r in opened] == [("BUILD", 2), ("DONE", 4)]
    closed = runs(api, f"project_id={P}&open=false")
    assert closed and all(r["left_at"] is not None for r in closed)
    pairs = {(r["item_id"], r["sequence"]) for r in opened + closed}
    assert len(pairs) == 6 and len(opened) + len(closed) == 6
    reviewing = runs(api, f"project_id={P}&state=reviewing")
    assert [(r["item_id"], r["state"]) for r in reviewing] == [("DONE", "reviewing")]
    since = (START + timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    kept = runs(api, f"project_id={P}&since={since}")
    # DONE's merged stay entered at exactly `since`, kept; BUILD's two after it.
    assert [(r["item_id"], r["sequence"]) for r in kept] == [
        ("BUILD", 2),
        ("BUILD", 1),
        ("DONE", 4),
    ]
    # since is the instant asked, whatever RFC 3339 form names it: an offset, more fraction
    # digits than Postgres keeps (all zero: the same instant), or a leap second.
    for same in ("2026-12-01T14:00:00+01:00", "2026-12-01T13:00:00.0000000000Z"):
        assert runs(api, f"project_id={P}&since={same.replace('+', '%2B')}") == kept, same
    assert len(runs(api, f"project_id={P}&since=2016-12-31T23:59:60Z")) == 6
    # A nanosecond after the merged stay entered: that stay precedes the cutoff, so it goes.
    after = runs(api, f"project_id={P}&since=2026-12-01T13:00:00.000000001Z")
    assert [(r["item_id"], r["sequence"]) for r in after] == [("BUILD", 2), ("BUILD", 1)]


@requires_postgres
def test_case_3_pages_follow_the_cursor_once_each(api: Api) -> None:
    seed(api)
    whole = [(r["item_id"], r["sequence"]) for r in runs(api, f"project_id={P}")]
    seen: list[tuple[str, int]] = []
    query = f"project_id={P}&limit=4"
    first = api.ws("GET", f"/runs?{query}", "viewer").body
    assert len(first["items"]) == 4 and first["next_cursor"]
    seen += [(r["item_id"], r["sequence"]) for r in first["items"]]
    second = api.ws("GET", f"/runs?{query}&cursor={first['next_cursor']}", "viewer").body
    assert second["next_cursor"] is None
    seen += [(r["item_id"], r["sequence"]) for r in second["items"]]
    assert seen == whole and len(set(seen)) == 6


@requires_postgres
def test_case_4_no_stay_detail_is_served(api: Api) -> None:
    seed(api)
    reply = api.ws("GET", f"/runs?project_id={P}", "admin")
    assert reply.status == 200, reply.body
    text = json.dumps(reply.body)
    assert FINDING_KEY not in text and FINDING_TEXT not in text
    for stay in reply.body["items"]:
        assert not set(stay) & {"detail", "findings", "answers", "reason", "verdict", "cause"}
    # The detail is stored on the reviewing stay: the item's own read serves it redacted.
    assert any(r["state"] == "reviewing" for r in reply.body["items"])


@requires_postgres
def test_case_5_scope_roles_and_bad_queries(api: Api) -> None:
    seed(api)
    # The grooming agent's token is confined to Q: P is refused, Q is read.
    assert api.ws("GET", f"/runs?project_id={P}", "grooming-agent").status == 403
    assert api.ws("GET", f"/runs?project_id={Q}", "grooming-agent").status == 200
    # A role without the read.
    assert api.ws("GET", f"/runs?project_id={Q}", "sensor").status == 403
    malformed = (
        "since=yesterday",
        "since=2026-12-01T09:00:00",
        "since=2026-12-01T09:00:00%2B00:60",  # an offset's minutes run 00-59
        "since=2026-12-01T09:00:00%2B24:00",
        "since=2026-12-01T09:00:60Z",  # a leap second ends a UTC day only
        "limit=0",
        "limit=x",
        "open=1",
        # Given, but empty: malformed, never read as absent.
        "since=",
        "limit=",
        "open=",
        "state=",
        "cursor=",
        "since",
    )
    for bad in malformed:
        reply = api.ws("GET", f"/runs?project_id={P}&{bad}", "viewer")
        assert reply.status == 400, (bad, reply.status, reply.body)
    assert api.ws("GET", "/runs", "viewer").status == 400


@requires_postgres
def test_since_second_60_only_at_a_real_leap_second(api: Api) -> None:
    """sy-api-runs-finding-6cf24664f2d6b416, CASE 1: second 60 is a leap second only at the end
    of a UTC day that had one (IERS, 1972-06-30 to 2016-12-31); any other is refused."""
    seed(api)
    for bad in ("2026-12-01T23:59:60Z", "2026-12-02T00:59:60%2B01:00"):
        reply = api.ws("GET", f"/runs?project_id={P}&since={bad}", "viewer")
        assert reply.status == 400, (bad, reply.status, reply.body)
        assert reply.body == api.ws("GET", f"/runs?project_id={P}&since=x", "viewer").body
    leap = runs(api, f"project_id={P}&since=2016-12-31T23:59:60Z")
    assert leap == runs(api, f"project_id={P}") and len(leap) == 6
    assert runs(api, f"project_id={P}&since=2017-01-01T00:59:60%2B01:00") == leap


@requires_postgres
def test_since_at_the_end_of_the_calendar_with_an_offset_answers(api: Api) -> None:
    """CASE 2: the offset is applied before rounding, so this valid instant (UTC cutoff
    9999-12-31T23:00:00Z) is answered, with no stays at or after it, never a 500."""
    seed(api)
    since = "9999-12-31T23:59:59.9999999%2B01:00"
    assert runs(api, f"project_id={P}&since={since}") == []


@requires_postgres
def test_since_past_the_representable_end_is_an_empty_page(api: Api) -> None:
    """CASE 3: a cutoff after the latest representable instant keeps nothing: 200, empty."""
    seed(api)
    for since in ("9999-12-31T23:59:59.9999999Z", "9999-12-31T23:59:59.999999-00:01"):
        reply = api.ws("GET", f"/runs?project_id={P}&since={since}", "viewer")
        assert reply.status == 200, (since, reply.status, reply.body)
        assert reply.body == {"items": [], "next_cursor": None}, since


@requires_postgres
def test_since_in_year_zero_reads_its_utc_cutoff(api: Api) -> None:
    """since-year-zero-utc-cutoff: a local year 0000 is valid RFC 3339; the cutoff is the UTC
    instant, so one Python and Postgres hold is answered as its UTC form is, never a 400."""
    seed(api)
    every = runs(api, f"project_id={P}")
    assert len(every) == 6
    utc = runs(api, f"project_id={P}&since=0001-01-01T00:01:00Z")
    assert utc == every
    for since in (
        "0000-12-31T23:59:59.9999999-00:01",  # UTC cutoff 0001-01-01T00:01:00Z
        "0000-12-31T23:59:59Z",  # before the earliest instant: every stay is after it
        "0000-02-29T12:00:00-23:59",  # year 0 is a leap year
        "0000-01-01T00:00:00-23:59",  # still before year 1 in UTC: not past the end
    ):
        reply = api.ws("GET", f"/runs?project_id={P}&since={since}", "viewer")
        assert reply.status == 200, (since, reply.status, reply.body)
        assert runs(api, f"project_id={P}&since={since}") == utc, since
    for bad in ("0000-02-30T00:00:00Z", "0000-12-31T23:59:60-00:01"):
        reply = api.ws("GET", f"/runs?project_id={P}&since={bad}", "viewer")
        assert reply.status == 400, (bad, reply.status, reply.body)
