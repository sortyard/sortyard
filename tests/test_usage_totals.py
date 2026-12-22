"""Acceptance (sy-usage-totals, owner intent I99): what each project used in a period.

getUsage (GET /v1/workspaces/{workspace_id}/usage?from=&to=&project_id=) is called over HTTP
against the API service and a real Postgres. The items' stays, and the stats a stay is closed
with, are recorded through the ledger's one record step, as the item workflow records them.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import psycopg
import pytest

from sortyard.api import auth
from sortyard.kernel.ledger import Ledger
from tests.api_harness import WS, Api, Response, role_binding, running_api
from tests.kernel_db import enter
from tests.pg import requires_postgres

START = datetime(2026, 12, 7, tzinfo=UTC)
END = START + timedelta(days=1)
SUMS = (
    "duration_ms", "turns", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens",
)  # fmt: skip
BUILD = dict(zip(SUMS, (60_000, 12, 1_000, 300, 5_000, 700), strict=True))
REBUILD = dict(zip(SUMS, (30_000, 5, 400, 100, 2_000, 50), strict=True))
REVIEW = dict(zip(SUMS, (20_000, 3, 800, 90, 0, 0), strict=True))
OTHER = dict(zip(SUMS, (7_000, 2, 70, 7, 1, 2), strict=True))
ZERO = dict.fromkeys(SUMS, 0)


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


class Items:
    """Items whose stays are recorded as the item workflow records them."""

    def __init__(self, api: Api) -> None:
        self.connect = functools.partial(psycopg.connect, api.conninfo, autocommit=True)

    def item(self, item: str, project: str) -> None:
        Ledger(self.connect).create_item(
            tenant=WS, item=item, project=project, title=f"Item {item}"
        )

    def enter(
        self, item: str, state: str, at: datetime, stats: dict[str, int] | None = None, **more: Any
    ) -> int:
        """The item enters `state` at `at`; the stay it leaves is closed with its Job's `stats`."""
        left: dict[str, Any] = {} if stats is None else {"left_detail": {"stats": stats}}
        return enter(self.connect, item, state, entered_at=at.isoformat(), **left, **more)

    def built_and_reviewed(
        self,
        item: str,
        project: str,
        at: datetime,
        build: dict[str, int] | None,
        review: dict[str, int] | None,
    ) -> None:
        """Its building stay ends an hour after `at`, its reviewing stay three hours after."""
        self.item(item, project)
        self.enter(item, "building", at)
        self.enter(item, "checking", at + timedelta(hours=1), build)
        self.enter(item, "reviewing", at + timedelta(hours=2))
        self.enter(item, "merging", at + timedelta(hours=3), review)


def usage(api: Api, role: str = "viewer", token: str | None = None, **query: str) -> Response:
    asked = {"from": START.isoformat(), "to": END.isoformat(), **query}
    path = f"/v1/workspaces/{WS}/usage?{urlencode(asked)}"
    return api.call("GET", path, token=token) if token else api.call("GET", path, role)


def row(project: str, stage: str, jobs: int, sums: dict[str, int], without: int) -> dict[str, Any]:
    return {
        "project_id": project,
        "stage": stage,
        "jobs": jobs,
        **sums,
        "stays_without_stats": without,
    }


def added(*stats: dict[str, int]) -> dict[str, int]:
    return {name: sum(one[name] for one in stats) for name in SUMS}


def two_projects(api: Api) -> Items:
    items = Items(api)
    items.built_and_reviewed("a-1", "proj-a", START, BUILD, REVIEW)
    items.built_and_reviewed("a-2", "proj-a", START, REBUILD, REVIEW)
    items.built_and_reviewed("b-1", "proj-b", START, OTHER, None)
    return items


@requires_postgres
def test_case_1_the_sums_per_project_and_stage(api: Api) -> None:
    """CASE 1: two projects with building and reviewing stays; the checks and merges between
    them run no Job and are not listed. Admin, operator and viewer may ask."""
    two_projects(api)
    for role in ("admin", "operator", "viewer"):
        reply = usage(api, role)
        assert reply.status == 200, reply.body
        assert reply.body["items"] == [
            row("proj-a", "building", 2, added(BUILD, REBUILD), 0),
            row("proj-a", "reviewing", 2, added(REVIEW, REVIEW), 0),
            row("proj-b", "building", 1, OTHER, 0),
            row("proj-b", "reviewing", 0, ZERO, 1),
        ]
    assert usage(api, "filer").status == 403


@requires_postgres
def test_case_2_the_period_and_the_project_leave_the_rest_out(api: Api) -> None:
    """CASE 2: a stay counts in the period it ended in (`from` included, `to` not), an open one
    in none; project_id keeps one project."""
    items = two_projects(api)
    # Its building stay ends an instant before the period, its reviewing stay inside it.
    items.item("a-early", "proj-a")
    items.enter("a-early", "building", START - timedelta(hours=1))
    items.enter("a-early", "reviewing", START - timedelta(microseconds=1), OTHER)
    items.enter("a-early", "merging", START, OTHER)
    # Its building stay ends just as the period does; its reviewing stay is still open.
    items.item("a-late", "proj-a")
    items.enter("a-late", "building", START)
    items.enter("a-late", "reviewing", END, OTHER)

    reply = usage(api, project_id="proj-a")
    assert reply.status == 200, reply.body
    assert reply.body["items"] == [
        row("proj-a", "building", 2, added(BUILD, REBUILD), 0),
        row("proj-a", "reviewing", 3, added(REVIEW, REVIEW, OTHER), 0),
    ]
    # A period that is missing, empty, malformed or backwards, and an empty project, are refused.
    for bad in (
        {"from": ""},
        {"to": "2026-12-08"},
        {"to": START.isoformat()},
        {"project_id": ""},
    ):
        assert usage(api, **bad).status == 400, bad
    assert api.ws("GET", "/usage", "viewer").status == 400


@requires_postgres
def test_a_period_finer_than_the_ledgers_microseconds_is_ordered_as_asked(api: Api) -> None:
    """Bounds are compared as given, not as rounded: a period inside one microsecond is valid
    and empty; one that is empty or backwards by less than a microsecond is refused."""
    items = Items(api)
    items.built_and_reviewed("a-1", "proj-a", START - timedelta(hours=1), BUILD, None)
    second = "2026-12-07T00:00:00"  # the build ended at exactly this instant
    for start, end in (
        (".0000001Z", ".0000002Z"),
        (".0000001Z", ".00000011Z"),
        (".0000009Z", ".000001Z"),
        (".0000001Z", ".0000002+00:00"),
    ):
        reply = usage(api, **{"from": second + start, "to": second + end})
        assert (reply.status, reply.body.get("items")) == (200, []), (start, end, reply.body)
    reply = usage(api, **{"from": second + "Z", "to": second + ".0000001Z"})
    assert reply.body["items"] == [row("proj-a", "building", 1, BUILD, 0)]
    for start, end in (
        (".0000002Z", ".0000001Z"),
        (".0000001Z", ".00000010Z"),
        (".0000001Z", "Z"),
        (".0Z", "Z"),
    ):
        assert usage(api, **{"from": second + start, "to": second + end}).status == 400, end
    # The same instant in another offset, and a later one that reads as earlier.
    fine = {"from": second + ".0000001Z", "to": "2026-12-06T23:00:00.0000001-01:00"}
    assert usage(api, **fine).status == 400
    fine["to"] = "2026-12-06T23:00:00.0000002-01:00"
    assert usage(api, **fine).status == 200


@requires_postgres
def test_case_3_a_stage_without_stats_is_listed_with_zero_sums(api: Api) -> None:
    """CASE 3: stays without stats are counted, never dropped; a stat a Job did not report is
    zero."""
    items = Items(api)
    items.built_and_reviewed("a-1", "proj-a", START, None, {"turns": 4})
    items.built_and_reviewed("a-2", "proj-a", START, None, None)
    assert usage(api).body["items"] == [
        row("proj-a", "building", 0, ZERO, 2),
        row("proj-a", "reviewing", 1, {**ZERO, "turns": 4}, 1),
    ]


@requires_postgres
def test_a_stay_interrupted_and_resumed_is_one_stay(api: Api) -> None:
    """A request interrupts a build and a decision resumes it: one dispatch, one Job, whose
    stats are on the run it ended with. The run before is no stay without stats."""
    items = Items(api)
    items.item("a-1", "proj-a")
    dispatch = items.enter("a-1", "building", START)
    for hour in (1, 2):  # interrupted twice
        at = START + timedelta(hours=hour)
        items.enter("a-1", "decision", at, cause="request")
        assert usage(api).body["items"] == []  # the decision is pending: it may resume
        items.enter("a-1", "building", at, cause="decision", dispatch=dispatch)
        assert usage(api).body["items"] == []  # still open
    items.enter("a-1", "checking", START + timedelta(hours=3), BUILD)
    assert usage(api).body["items"] == [row("proj-a", "building", 1, BUILD, 0)]


@requires_postgres
def test_an_interrupted_stay_ends_when_the_decision_sends_the_item_elsewhere(api: Api) -> None:
    """A stay a request interrupted counts once the decision did not resume it, whatever its
    stage; one that ended into a decision by itself (no request) cannot resume and counts at
    once."""
    items = Items(api)
    for item, stage in (("a-1", "building"), ("a-2", "reviewing")):
        items.item(item, "proj-a")
        items.enter(item, stage, START)
        items.enter(item, "decision", START + timedelta(hours=1), cause="request")
    assert usage(api).body["items"] == []
    items.enter("a-1", "waiting", START + timedelta(hours=2), cause="decision")
    assert usage(api).body["items"] == [row("proj-a", "building", 0, ZERO, 1)]
    # Answered with new work in the same stage: another dispatch, so the first stay ended.
    items.enter("a-2", "reviewing", START + timedelta(hours=2), cause="decision")
    ended = [row("proj-a", "building", 0, ZERO, 1), row("proj-a", "reviewing", 0, ZERO, 1)]
    assert usage(api).body["items"] == ended
    items.enter("a-2", "decision", START + timedelta(hours=3), REVIEW)
    ended[1] = row("proj-a", "reviewing", 1, REVIEW, 1)
    assert usage(api).body["items"] == ended


@requires_postgres
def test_case_4_a_confined_caller_sees_only_its_project(api: Api) -> None:
    """CASE 4: a viewer confined to proj-b gets proj-b's sums, asked for or not, and is refused
    proj-a's."""
    two_projects(api)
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
    binding = role_binding("rb-b-viewer", "operator", "op-b-viewer", "viewer")
    binding["scope"] = {"kind": "project", "ref": "proj-b"}
    api.insert("role_binding", binding)
    with api.db() as conn:
        token = auth.issue_operator_token(conn, binding["id"], on_behalf_of="test-operator").token
    own = [row("proj-b", "building", 1, OTHER, 0), row("proj-b", "reviewing", 0, ZERO, 1)]
    assert usage(api, token=token).body["items"] == own
    assert usage(api, token=token, project_id="proj-b").body["items"] == own
    refused = usage(api, token=token, project_id="proj-a")
    assert (refused.status, refused.body["reason_code"]) == (403, "project_scope")
