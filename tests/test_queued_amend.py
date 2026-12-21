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

import threading
import time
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
    itself = amend(api, "cyc-a", blocked_by=["cyc-a"])
    assert (itself.status, itself.body["reason_code"]) == (422, "cycle")
    assert itself.body["cycle"] == ["cyc-a", "cyc-a"]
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


def test_a_cycle_along_a_long_chain_is_named_without_running_out_of_stack() -> None:
    """The walk is not recursive: a chain longer than Python's recursion limit is walked."""
    length = 5000
    rows = [(f"n{i}", f"n{i + 1}") for i in range(length)]

    class Rows:
        def execute(self, *_: Any) -> Any:
            return self

        def fetchall(self) -> list[tuple[str, str]]:
            return rows

    cycle = handlers.link_cycle(Rows(), WS, f"n{length}", ["n0"])
    assert cycle is not None and len(cycle) == length + 2
    assert cycle[0] == cycle[-1] == f"n{length}" and cycle[1:4] == ["n0", "n1", "n2"]
    assert handlers.link_cycle(Rows(), WS, "other", ["n0"]) is None


def test_a_change_of_json_type_is_a_change(api: Api) -> None:
    """1 and true are equal in Python, not in JSON: changing one to the other is an amendment."""
    admit(api, "amend-typed")
    first = amend(api, "amend-typed", spec={**SPEC, "flag": 1})
    assert (first.status, first.body["version"]) == (200, 2), first.body
    reply = amend(api, "amend-typed", spec={**SPEC, "flag": True})
    assert (reply.status, reply.body["version"]) == (200, 3), reply.body
    assert reply.body["inputs"]["spec"]["flag"] is True
    got = api.ws("GET", "/items/amend-typed", "viewer").body
    assert got["spec"]["flag"] is True and got["input_version"] == 3


def test_an_item_queued_again_after_work_refuses(api: Api) -> None:
    """An escalation gives the slot back and a recheck queues the item again: it has started
    work, so an amendment is still a decision answer (409)."""
    admit(api, "requeued")
    enter(api.db, "requeued", "admitted")
    enter(api.db, "requeued", "building")
    enter(api.db, "requeued", "escalated")
    enter(api.db, "requeued", "decision")
    enter(api.db, "requeued", "admitted")
    reply = amend(api, "requeued", spec=NEW_SPEC)
    assert (reply.status, reply.body["reason_code"]) == (409, "in_work"), reply.body
    assert "an amendment in flight is a decision answer" in reply.body["detail"]


def test_links_moved_by_a_replacement_are_a_new_input_version(api: Api) -> None:
    """Admission with replaces moves what waited on the replaced item: each moved item gets a
    version holding its new links, so no version is read with links it was not written with."""
    admit(api, "old")
    admit(api, "waiter", ["old"])
    assert amend(api, "waiter", priority=4).body["version"] == 2
    for state in ("admitted", "decision", "withdrawn"):
        enter(api.db, "old", state)
    body = {
        "id": "new",
        "project_id": "proj-a",
        "title": "new",
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": SPEC,
        "replaces": "old",
    }
    assert api.ws("POST", "/items", "operator", body).status == 201
    got = api.ws("GET", "/items/waiter", "viewer").body
    assert (got["blocked_by"], got["input_version"], got["priority"]) == (["new"], 3, 4)
    with api.db() as conn:
        stored = conn.execute(
            "SELECT version, blocked_by, priority FROM sortyard.item_input"
            " WHERE workspace_id = %s AND item_id = %s ORDER BY version",
            (WS, "waiter"),
        ).fetchall()
    assert stored == [(2, ["old"], 4), (3, ["new"], 4)]
    reply = amend(api, "waiter", blocked_by=[])
    assert reply.body["version"] == 4
    timeline = api.ws("GET", "/items/waiter/timeline", "viewer").body["items"]
    last = [e for e in timeline if e["transition"]["name"] == "amend"][-1]
    assert last["facts"]["changed"] == {"blocked_by": {"from": ["new"], "to": []}}


def test_an_amendment_waits_for_the_scheduler_holding_its_lane(api: Api) -> None:
    """The scheduler reads readiness and grants the slot under its lane's lock: an amendment
    takes that lock too, so the scheduler cannot grant on links read before it."""
    admit(api, "laned")
    admit(api, "blocker")
    replies: list[Any] = []
    with api.db() as holder, holder.transaction():
        holder.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"lane:{LANE.name}",))
        worker = threading.Thread(
            target=lambda: replies.append(amend(api, "laned", blocked_by=["blocker"]))
        )
        worker.start()
        time.sleep(1.0)
        assert worker.is_alive() and not replies  # waiting on the lane lock
        # The scheduler grants while it holds the lock: the amendment then sees the grant.
        holder.execute(
            "INSERT INTO sortyard.item_slot (workspace_id, item_id, lane) VALUES (%s, %s, %s)",
            (WS, "laned", LANE.name),
        )
    worker.join(30)
    assert replies and replies[0].status == 409, replies
    assert api.ws("GET", "/items/laned", "viewer").body["blocked_by"] == []


@requires_postgres
def test_amending_in_place_is_off_by_the_deployment_setting(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a release that does not read input versions is the rollback target, the estate
    turns amending off (chart items.amendInPlace): that release would dispatch an amended item
    on its first spec."""
    admit(api, "amend-off")
    monkeypatch.setenv(handlers.AMEND_ENV, "false")
    refused = amend(api, "amend-off", spec={**SPEC, "outcome": "changed"})
    assert refused.status == 503 and handlers.AMEND_ENV in str(refused.body), refused.body
    monkeypatch.setenv(handlers.AMEND_ENV, "true")
    assert amend(api, "amend-off", spec={**SPEC, "outcome": "changed"}).status == 200


@requires_postgres
def test_an_amended_spec_holding_answers_or_proof_keys_is_shown_whole(api: Api) -> None:
    """The timeline withholds only worker evidence (a proof of commands, answers as codes):
    an item's own inputs under the same names are shown as they were given."""
    admit(api, "amend-keys")
    spec = {
        **SPEC,
        "answers": {"codes": "a legitimate item input"},
        "proof": [{"command": "make check", "output": "expected: ok"}],
    }
    assert amend(api, "amend-keys", spec=spec).status == 200
    timeline = api.ws("GET", "/items/amend-keys/timeline", "viewer").body
    (event,) = [e for e in timeline["items"] if e["transition"]["name"] == "amend"]
    assert event["facts"]["changed"]["spec"]["to"] == spec


def test_an_amendment_never_adds_or_drops_the_noncode_marker(api: Api) -> None:
    """sy-noncode-route (finding: activation from the latest spec alone): the non-code route is
    activated by the marker the item was admitted with, so an amendment that would add
    `workflow: noncode` to an unmarked item, or drop it from a marked one, is refused 422
    `noncode-marker-fixed` and writes no input version; one that keeps it is taken."""
    made = api.ws(
        "POST",
        "/definitions/state-table/versions",
        "operator",
        {"follow": "noncode-stage", "project_id": "proj-a", "reason": "non-code work"},
    )
    assert made.status == 201, made.body
    admit(api, "amend-plain")
    # Each marked spec declares the delivery artifact a non-code item answers with, so only the
    # marker differs between what is refused and what is taken.
    marked_spec = {
        **SPEC,
        "workflow": "noncode",
        "acceptance": [{"name": "the answer", "test": "artifact:answer"}],
    }
    amended_marked = {
        "workflow": "noncode",
        "outcome": "the amended written answer",
        "acceptance": [{"name": "the amended answer", "test": "artifact:answer"}],
    }
    marked = {
        "id": "amend-marked",
        "project_id": "proj-a",
        "title": "a marked item",
        "lane": LANE.name,
        "repository": "walwarden/app",
        "spec": marked_spec,
    }
    assert api.ws("POST", "/items", "operator", marked).status == 201
    for item, spec in (
        ("amend-plain", amended_marked),
        ("amend-marked", NEW_SPEC),
    ):
        refused = amend(api, item, spec=spec)
        assert refused.status == 422, (item, refused.body)
        assert "noncode-marker-fixed" in str(refused.body), refused.body
    with api.db() as conn:
        kept = conn.execute(
            "SELECT count(*) FROM sortyard.item_input WHERE workspace_id = %s", (WS,)
        ).fetchone()
    assert kept is not None and kept[0] == 0
    for item, admitted in (("amend-plain", SPEC), ("amend-marked", marked_spec)):
        got = api.ws("GET", f"/items/{item}", "viewer").body
        assert (got["spec"], got["input_version"]) == (admitted, 1), got
    taken = amend(api, "amend-marked", spec=amended_marked)
    assert taken.status == 200, taken.body
    assert (taken.body["version"], taken.body["inputs"]["spec"]) == (2, amended_marked)
    got = api.ws("GET", "/items/amend-marked", "viewer").body
    assert (got["spec"], got["input_version"]) == (amended_marked, 2), got
    assert got["spec"]["workflow"] == "noncode"
