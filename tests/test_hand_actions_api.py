"""Acceptance (sy-hand-actions-metric, FIX-CHECKLIST class 6): hand actions per merged item,
through the API.

getProjectHandActions (GET /v1/workspaces/{workspace_id}/projects/{project_id}/hand-actions
?since=&until=) is called over HTTP against the API service and a real Postgres. Items are
recorded through the ledger's record step, as their workflow records them; a person's acts
through the audit log, as the API writes them. The count is sortyard-exit-report's (one
function), so the two agree.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import psycopg
import pytest

from sortyard.api import auth, store
from sortyard.kernel.ledger import Ledger
from sortyard.report.exit_report import report
from tests.api_harness import WS, Api, role_binding, running_api
from tests.kernel_db import enter
from tests.pg import requires_postgres

PROJECT = "proj-a"
START = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
UNTIL = START + timedelta(days=2)
OPERATOR = {"kind": "operator", "id": "op-joe"}

STRAIGHT: list[tuple[str, dict[str, Any]]] = [
    ("preflight", {}),
    ("building", {}),
    ("checking", {}),
    ("reviewing", {}),
    ("merging", {}),
    ("merged", {}),
]
_REQUEST = {"id": "req-1", "answer": "go-on", "reason": "unstick it", "by": {"id": "op-joe"}}
REQUESTED: list[tuple[str, dict[str, Any]]] = [
    ("preflight", {}),
    ("building", {}),
    ("decision", {"cause": "request", "request": _REQUEST}),
    (
        "building",
        {
            "cause": "decision",
            "decision": {"question": {"cause": "request"}, "answer": "go-on", "source": "policy"},
        },
    ),
    ("checking", {}),
    ("reviewing", {}),
    ("merging", {}),
    ("merged", {}),
]
WITHDRAWN: list[tuple[str, dict[str, Any]]] = [
    ("preflight", {}),
    ("building", {}),
    (
        "decision",
        {"cause": "request", "request": {**_REQUEST, "id": "req-2", "answer": "withdraw"}},
    ),
    ("withdrawn", {"cause": "decision", "decision": {"answer": "withdraw", "source": "policy"}}),
]


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


class Seed:
    def __init__(self, api: Api) -> None:
        self.connect = functools.partial(psycopg.connect, api.conninfo, autocommit=True)
        self.at = START

    def tick(self) -> str:
        self.at += timedelta(minutes=1)
        return self.at.isoformat()

    def item(self, item: str, path: list[tuple[str, dict[str, Any]]]) -> None:
        Ledger(self.connect).create_item(tenant=WS, item=item, project=PROJECT, title=item)
        enter(self.connect, item, "admitted", entered_at=self.tick())
        for state, fields in path:
            enter(self.connect, item, state, entered_at=self.tick(), **fields)


def hand_actions(api: Api, role: str = "viewer", token: str | None = None) -> Any:
    query = f"since={quote(START.isoformat())}&until={quote(UNTIL.isoformat())}"
    path = f"/v1/workspaces/{WS}/projects/{PROJECT}/hand-actions?{query}"
    if token is not None:
        return api.call("GET", path, token=token)
    return api.call("GET", path, role)


def by_id(body: Any) -> dict[str, Any]:
    return {entry["item_id"]: entry for entry in body["items"]}


@requires_postgres
def test_case_1_merged_two_hands_one_half_a_hand_per_merged_item(api: Api) -> None:
    seed = Seed(api)
    seed.item("free", STRAIGHT)
    seed.item("asked", REQUESTED)
    reply = hand_actions(api)
    assert reply.status == 200, reply.body
    assert reply.body["totals"] == {"merged": 2, "hands": 1, "hands_per_merged_item": 0.5}
    items = by_id(reply.body)
    assert items["free"]["hand_count"] == 0 and items["free"]["hands"] == []
    assert items["asked"]["state"] == "merged" and items["asked"]["merged"] is True
    assert items["asked"]["hand_count"] == 1
    (hand,) = items["asked"]["hands"]
    assert hand["kind"] == "request" and hand["ts"]


@requires_postgres
def test_case_2_an_operator_action_after_admission_is_a_hand_admission_is_not(api: Api) -> None:
    seed = Seed(api)
    seed.item("acted", STRAIGHT)
    seed.item("admitted-only", STRAIGHT)
    with seed.connect() as conn:
        # Admission is audited as the item's creation: no hand.
        store.audit(conn, WS, OPERATOR, "create", "item", "admitted-only", None, {"id": "x"})
        store.audit(conn, WS, OPERATOR, "create", "item", "acted", None, {"id": "acted"})
        store.audit(conn, WS, OPERATOR, "update", "item", "acted", None, {"title": "renamed"})
    reply = hand_actions(api)
    assert reply.status == 200, reply.body
    items = by_id(reply.body)
    assert items["admitted-only"]["hand_count"] == 0
    assert items["acted"]["hand_count"] == 1
    assert [hand["kind"] for hand in items["acted"]["hands"]] == ["operator"]
    assert reply.body["totals"]["hands"] == 1


@requires_postgres
def test_case_3_a_withdrawn_item_is_listed_with_its_hands_not_merged(api: Api) -> None:
    seed = Seed(api)
    seed.item("done", STRAIGHT)
    seed.item("gone", WITHDRAWN)
    reply = hand_actions(api)
    assert reply.status == 200, reply.body
    gone = by_id(reply.body)["gone"]
    assert gone["merged"] is False and gone["state"] == "withdrawn"
    assert gone["hand_count"] == 1 and gone["hands"][0]["kind"] == "request"
    assert reply.body["totals"]["merged"] == 1


@requires_postgres
def test_case_4_the_exit_report_and_the_api_count_the_same_hands(api: Api) -> None:
    seed = Seed(api)
    seed.item("free", STRAIGHT)
    seed.item("asked", REQUESTED)
    seed.item("gone", WITHDRAWN)
    with seed.connect() as conn:
        store.audit(conn, WS, OPERATOR, "update", "item", "free", None, {"title": "renamed"})
        found = report(conn, WS, PROJECT, START, UNTIL)
    reply = hand_actions(api)
    assert reply.status == 200, reply.body
    assert found["hand_count"] == reply.body["totals"]["hands"] == 3
    for entry in found["items"]:
        assert len(entry["hands"]) == by_id(reply.body)[entry["item"]]["hand_count"]


@requires_postgres
def test_case_5_a_token_without_read_on_the_project_is_refused(api: Api) -> None:
    Seed(api).item("free", STRAIGHT)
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
    refused = hand_actions(api, token=token)
    assert refused.status == 403
    assert refused.body["reason_code"] == "project_scope"
    assert hand_actions(api, "filer").status == 403
