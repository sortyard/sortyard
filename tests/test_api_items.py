"""Acceptance (SY-API-ITEM-RERANK): rankItem moves an item that has not started within its
lane's queue.

- It needs operator or admin, and a reason; exactly one of before, after, top, bottom.
- One audit-log entry (who, the item, old and new neighbours, the reason) and one event on the
  item's timeline.
- A target in another lane or project is refused; so is an item that has started.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.kernel import capabilities
from sortyard.kernel.ledger import Ledger
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.pg import requires_postgres
from tests.test_tracker_view import enter

LANE = capabilities.load(capabilities.example_text())
SPEC = {
    "outcome": "an item is ranked",
    "acceptance": [{"test": "tests/test_api_items.py", "name": "it is ranked"}],
}


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))


def admit(api: Api, item: str, project: str = "proj-a", lane: str = LANE.name) -> None:
    body = {
        "id": item,
        "project_id": project,
        "title": f"Item {item}",
        "lane": lane,
        "repository": next(iter(LANE.repositories)),
        "spec": SPEC,
    }
    assert api.ws("POST", "/items", "operator", body).status in (200, 201)


def rank(api: Api, item: str, body: dict[str, Any], role: str = "operator") -> Any:
    return api.ws("POST", f"/items/{item}/rank", role, body)


def queue_order(api: Api, *items: str) -> list[str]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT id FROM sortyard.item WHERE workspace_id = %s AND id = ANY(%s)"
            " ORDER BY rank, position",
            (WS, list(items)),
        ).fetchall()
    return [row[0] for row in rows]


@requires_postgres
def test_rank_moves_an_item_and_writes_one_audit_entry_and_one_timeline_event(api: Api) -> None:
    items = [f"rk-move-{n}" for n in range(4)]
    for item in items:
        admit(api, item)
    reply = rank(api, items[3], {"top": True, "reason": "urgent"})
    assert reply.status == 200, reply.body
    assert reply.body["after"] is None and reply.body["before"] == items[0]
    assert queue_order(api, *items) == [items[3], *items[:3]]
    assert rank(api, items[3], {"bottom": True, "reason": "later"}).status == 200
    assert queue_order(api, *items) == items
    assert rank(api, items[2], {"before": items[0], "reason": "x"}).status == 200
    assert rank(api, items[0], {"after": items[3], "reason": "x"}).status == 200
    assert queue_order(api, *items) == [items[2], items[1], items[3], items[0]]
    with api.db() as conn:
        audits = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE doc -> 'object' ->> 'id' = %s"
            " AND doc -> 'object' ->> 'kind' = 'item' AND doc ->> 'action' = 'update'",
            [items[3]],
        ).fetchall()
    assert len(audits) == 2  # the move to the top and the move to the bottom
    first = audits[0][0]
    assert first["reason"] == "urgent" and first["actor"]
    assert (first["before"]["after"], first["before"]["before"]) == (items[2], None)
    assert (first["after"]["after"], first["after"]["before"]) == (None, items[0])
    timeline = api.ws("GET", f"/items/{items[3]}/timeline", "viewer").body["items"]
    assert [e["transition"]["name"] for e in timeline].count("rank") == len(audits)


@requires_postgres
def test_rank_needs_a_role_a_reason_and_exactly_one_place(api: Api) -> None:
    for item in ("rk-val-1", "rk-val-2"):
        admit(api, item)
    ok = {"top": True, "reason": "why"}
    assert rank(api, "rk-val-2", ok, "viewer").status == 403
    assert rank(api, "rk-val-2", ok, "conductor").status == 403
    assert rank(api, "rk-val-2", ok, "admin").status == 200
    assert rank(api, "rk-val-2", {"top": True}).status == 422
    assert rank(api, "rk-val-2", {"top": True, "reason": ""}).status == 422
    assert rank(api, "rk-val-2", {"reason": "why"}).status == 422
    both = {"top": True, "before": "rk-val-1", "reason": "why"}
    assert rank(api, "rk-val-2", both).status == 422
    assert rank(api, "rk-val-2", {"top": False, "reason": "why"}).status == 422
    assert rank(api, "rk-missing", ok).status == 404


@requires_postgres
def test_rank_refuses_a_target_in_another_lane_or_project_and_an_item_that_started(
    api: Api,
) -> None:
    admit(api, "rk-ref-1")
    admit(api, "rk-ref-2")
    admit(api, "rk-ref-other-project", project="proj-b")
    refused = rank(api, "rk-ref-1", {"before": "rk-ref-other-project", "reason": "x"})
    assert refused.status == 409 and refused.body["reason_code"] == "anchor", refused.body
    assert rank(api, "rk-ref-1", {"before": "rk-ref-1", "reason": "x"}).status == 409
    assert rank(api, "rk-ref-1", {"before": "rk-nothing", "reason": "x"}).status == 409
    with api.db() as conn:  # a second lane, as the item's spec says
        conn.execute(
            "UPDATE sortyard.item_spec SET lane = %s WHERE workspace_id = %s AND item_id = %s",
            ("elsewhere", WS, "rk-ref-2"),
        )
    refused = rank(api, "rk-ref-1", {"after": "rk-ref-2", "reason": "x"})
    assert refused.status == 409 and refused.body["reason_code"] == "anchor"
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    now = datetime.now(UTC)
    enter(ledger, "rk-ref-1", 1, "admitted", now)
    assert rank(api, "rk-ref-1", {"top": True, "reason": "x"}).status == 200
    enter(ledger, "rk-ref-1", 2, "preflight", now)
    started = rank(api, "rk-ref-1", {"top": True, "reason": "x"})
    assert started.status == 409 and started.body["reason_code"] == "state"
