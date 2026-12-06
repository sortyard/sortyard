"""Acceptance (sy-queued-amend; DECISIONS.md SY-DEC-040, I117 amendment, P5): a queued item is
amended in place through the API (amendItem).

- An operator changes a queued item's spec and its links: the item keeps its id and its place
  in the queue, each change is a new input version beside the write-once item_spec, and its
  timeline shows who changed what and the previous value.
- A link change that would make a cycle is refused, naming the cycle.
- An item in work refuses the request (409), and the refusal says an amendment in flight is a
  decision answer.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.kernel_db import SPEC, enter
from tests.pg import requires_postgres
from tests.worker_harness import LANE

pytestmark = requires_postgres


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))


def admit(api: Api, item: str, blocked_by: list[str] | None = None) -> None:
    body = {
        "id": item,
        "project_id": "proj-a",
        "title": item,
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
        "blocked_by": blocked_by or [],
    }
    reply = api.ws("POST", "/items", "operator", body)
    assert reply.status == 201, reply.body


def amend(api: Api, item: str, role: str = "operator", **body: Any) -> Any:
    return api.ws("POST", f"/items/{item}/inputs", role, {"reason": "the spec was wrong", **body})


def queue_ids(api: Api) -> list[str]:
    reply = api.ws("GET", "/projects/proj-a/queue", "viewer")
    assert reply.status == 200, reply.body
    return [entry["id"] for entry in reply.body["items"] if entry["id"].startswith("amend-")]


NEW_SPEC = {
    "outcome": "the amended outcome",
    "acceptance": [{"name": "the amended test", "test": "tests/test_amended.py"}],
}


def test_an_operator_amends_a_queued_items_spec_and_links_in_place(api: Api) -> None:
    for item in ("amend-a", "amend-b", "amend-c"):
        admit(api, item)
    with api.db() as conn:
        positions = dict(
            conn.execute(
                "SELECT id, position FROM sortyard.item WHERE workspace_id = %s", (WS,)
            ).fetchall()
        )
    before = queue_ids(api)
    assert before == ["amend-a", "amend-b", "amend-c"]

    reply = amend(api, "amend-a", spec=NEW_SPEC, priority=3)
    assert reply.status == 200, reply.body
    assert reply.body["version"] == 2
    assert (reply.body["inputs"]["spec"], reply.body["inputs"]["priority"]) == (NEW_SPEC, 3)

    reply = amend(api, "amend-c", blocked_by=["amend-b"])
    assert reply.status == 200, reply.body
    assert reply.body["inputs"]["blocked_by"] == ["amend-b"]

    # The same id, the same row and place; the spec of now is the amended one.
    got = api.ws("GET", "/items/amend-a", "viewer")
    assert got.status == 200, got.body
    assert (got.body["id"], got.body["spec"]) == ("amend-a", NEW_SPEC)
    assert (got.body["input_version"], got.body["priority"]) == (2, 3)
    assert api.ws("GET", "/items/amend-c", "viewer").body["blocked_by"] == ["amend-b"]
    assert queue_ids(api) == before
    with api.db() as conn:
        assert positions == dict(
            conn.execute(
                "SELECT id, position FROM sortyard.item WHERE workspace_id = %s", (WS,)
            ).fetchall()
        )
        # The admitted spec is kept, written once; the amendment is a version beside it.
        admitted = conn.execute(
            "SELECT spec FROM sortyard.item_spec WHERE workspace_id = %s AND item_id = %s",
            (WS, "amend-a"),
        ).fetchone()
        assert admitted is not None and admitted[0] == SPEC
        versions = conn.execute(
            "SELECT version, spec FROM sortyard.item_input"
            " WHERE workspace_id = %s AND item_id = %s ORDER BY version",
            (WS, "amend-a"),
        ).fetchall()
        assert versions == [(2, NEW_SPEC)]
        with pytest.raises(psycopg.Error, match="written once"):
            conn.execute("UPDATE sortyard.item_input SET priority = 1")

    # A second amendment is version 3; version 2 stays as it was.
    reply = amend(api, "amend-a", spec=SPEC)
    assert reply.status == 200, reply.body
    assert reply.body["version"] == 3
    with api.db() as conn:
        count = conn.execute(
            "SELECT count(*) FROM sortyard.item_input WHERE workspace_id = %s AND item_id = %s",
            (WS, "amend-a"),
        ).fetchone()
        assert count is not None and count[0] == 2

    # The timeline: who changed what, and the previous value.
    timeline = api.ws("GET", "/items/amend-a/timeline", "viewer")
    assert timeline.status == 200, timeline.body
    amends = [e for e in timeline.body["items"] if e["transition"]["name"] == "amend"]
    assert len(amends) == 2
    first = amends[0]
    assert first["actor"] == api.call("GET", "/v1/session", "operator").body["actor"]
    assert first["facts"]["by"]["role"] == "operator"
    assert first["facts"]["reason"] == "the spec was wrong"
    assert first["facts"]["changed"] == {
        "spec": {"from": SPEC, "to": NEW_SPEC},
        "priority": {"from": None, "to": 3},
    }
    assert amends[1]["facts"]["changed"] == {"spec": {"from": NEW_SPEC, "to": SPEC}}
    assert (first["facts"]["previous_version"], first["facts"]["version"]) == (1, 2)

    # The same inputs again write nothing.
    reply = amend(api, "amend-a", spec=SPEC)
    assert (reply.status, reply.body["version"]) == (200, 3)
    # A viewer may not amend.
    assert amend(api, "amend-b", role="viewer", priority=1).status == 403


def test_an_amended_spec_must_still_name_an_outcome_and_an_acceptance_test(api: Api) -> None:
    admit(api, "amend-bad")
    reply = amend(api, "amend-bad", spec={"outcome": "no test"})
    assert reply.status == 422, reply.body
    assert any(r.startswith("no-acceptance-test") for r in reply.body["reasons"])
    reply = amend(api, "amend-bad", blocked_by=["no-such-item"])
    assert reply.status == 422, reply.body
    assert any(r.startswith("unknown-link") for r in reply.body["reasons"])


def test_a_link_change_that_would_make_a_cycle_is_refused_naming_the_cycle(api: Api) -> None:
    admit(api, "cyc-a")
    admit(api, "cyc-b", ["cyc-a"])
    admit(api, "cyc-c", ["cyc-b"])
    reply = amend(api, "cyc-a", blocked_by=["cyc-c"])
    assert reply.status == 422, reply.body
    assert reply.body["reason_code"] == "cycle"
    assert reply.body["cycle"] == ["cyc-a", "cyc-c", "cyc-b", "cyc-a"]
    assert "cyc-a -> cyc-c -> cyc-b -> cyc-a" in reply.body["detail"]
    assert amend(api, "cyc-a", blocked_by=["cyc-a"]).body["reason_code"] == "cycle"
    # Nothing was written.
    assert api.ws("GET", "/items/cyc-a", "viewer").body["blocked_by"] == []
    assert api.ws("GET", "/items/cyc-a", "viewer").body["input_version"] == 1


def test_an_item_in_work_refuses_and_says_an_amendment_in_flight_is_a_decision_answer(
    api: Api,
) -> None:
    admit(api, "busy")
    enter(api.db, "busy", "admitted")
    assert amend(api, "busy", priority=2).status == 200  # queued: amended in place
    enter(api.db, "busy", "building")
    reply = amend(api, "busy", spec=NEW_SPEC)
    assert reply.status == 409, reply.body
    assert reply.body["reason_code"] == "in_work"
    assert "an amendment in flight is a decision answer" in reply.body["detail"]
    assert "requestItemChange" in reply.body["detail"]
    assert api.ws("GET", "/items/busy", "viewer").body["spec"] == SPEC


def test_before_migration_0022_items_read_as_admitted_and_amending_answers_503(api: Api) -> None:
    """An upgrade starts the new pods before its migration Job: until 0022 is applied an item's
    inputs are what it was admitted with, and an amendment is refused rather than lost."""
    from sortyard.kernel import store

    admit(api, "early")
    with api.db() as conn:
        conn.execute("DROP TABLE sortyard.item_input")
    store._INPUTS_READY = False
    try:
        got = api.ws("GET", "/items/early", "viewer")
        assert got.status == 200, got.body
        assert (got.body["spec"], got.body["input_version"]) == (SPEC, 1)
        reply = amend(api, "early", priority=1)
        assert (reply.status, reply.body["reason_code"]) == (503, "migration")
    finally:
        store._INPUTS_READY = False  # the next test's database has 0022
