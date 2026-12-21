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

from sortyard.api import auth, handlers, store
from sortyard.kernel.item import workflow_id
from sortyard.kernel.ledger import Ledger
from sortyard.report.exit_report import report
from tests.api_harness import WS, Api, FakeSignals, FakeStarts, role_binding, running_api
from tests.kernel_db import SPEC, enter
from tests.pg import requires_postgres
from tests.worker_harness import LANE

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


@requires_postgres
def test_case_2_one_amendment_after_the_merge_is_one_hand_and_the_item_stays_merged(
    api: Api,
) -> None:
    # store.record writes the audit entry and the ledger event that references it: one act.
    seed = Seed(api)
    seed.item("amended", STRAIGHT)
    with seed.connect() as conn:
        store.record(
            conn,
            WS,
            OPERATOR,
            "item",
            "amended",
            action="update",
            transition="amend",
            before={"input_version": 1},
            after={"input_version": 2, "title": "renamed"},
            reason="clearer title",
        )
    with seed.connect() as conn:
        found = report(conn, WS, PROJECT, START, datetime.now(UTC) + timedelta(days=1))
    reply = api.call(
        "GET",
        f"/v1/workspaces/{WS}/projects/{PROJECT}/hand-actions?since={quote(START.isoformat())}",
        "viewer",
    )
    assert reply.status == 200, reply.body
    amended = by_id(reply.body)["amended"]
    assert amended["merged"] is True and amended["hand_count"] == 1
    assert [hand["kind"] for hand in amended["hands"]] == ["operator"]
    assert found["hand_count"] == reply.body["totals"]["hands"] == 1


@requires_postgres
def test_case_5_reads_by_a_person_are_no_hand_and_do_not_break_the_run(api: Api) -> None:
    # A protected read writes an AuditLog read entry and a read-stream ledger Event (object
    # kind protected_read): neither is a hand, in the exit report and the API alike.
    seed = Seed(api)
    seed.item("read-a", STRAIGHT)
    seed.item("read-b", STRAIGHT)
    for _ in range(5):
        assert api.ws("GET", "/items/read-a", "operator").status == 200
        assert api.ws("GET", "/items/read-a/log", "operator").status == 200
    with seed.connect() as conn:
        (reads,) = conn.execute(
            "SELECT count(*) FROM sortyard.event WHERE object_kind = 'protected_read'"
            " AND object_id IN ('item:read-a', 'item_log:read-a')"
        ).fetchone() or (0,)
        assert reads == 10
        until = datetime.now(UTC) + timedelta(days=1)
        found = report(conn, WS, PROJECT, START, until)
    reply = _window(api, START.isoformat(), until.isoformat())
    assert reply.status == 200, reply.body
    assert found["hand_count"] == reply.body["totals"]["hands"] == 0
    assert by_id(reply.body)["read-a"]["hand_count"] == 0
    assert by_id(reply.body)["read-a"]["merged"] is True
    assert found["longest_hands_off_run"] == {"length": 2, "items": ["read-a", "read-b"]}


def _window(api: Api, since: str, until: str | None) -> Any:
    query = f"since={quote(since)}" + ("" if until is None else f"&until={quote(until)}")
    return api.call("GET", f"/v1/workspaces/{WS}/projects/{PROJECT}/hand-actions?{query}", "viewer")


@requires_postgres
def test_the_window_is_half_open_at_the_ledgers_precision_and_bad_bounds_are_refused(
    api: Api,
) -> None:
    seed = Seed(api)
    seed.at = datetime(2026, 12, 7, 12, 0, 0, 123456, tzinfo=UTC) - timedelta(minutes=7)
    seed.item("edge", STRAIGHT)  # merged at 12:00:00.123456Z
    finer = "2026-12-07T12:00:00.1234561Z"
    assert _window(api, finer, "2026-12-08T00:00:00Z").body["items"] == []
    (inside,) = _window(api, "2026-12-07T00:00:00Z", finer).body["items"]
    assert inside["item_id"] == "edge"
    exact = "2026-12-07T12:00:00.123456Z"
    assert [i["item_id"] for i in _window(api, exact, "2026-12-08T00:00:00Z").body["items"]] == [
        "edge"
    ]
    assert _window(api, "2026-12-07T00:00:00Z", exact).body["items"] == []
    for since, until in (
        ("0001-01-01T00:00:00+01:00", None),
        ("2026-12-07T00:00:00Z", "9999-12-31T23:59:59-01:00"),
        ("2026-12-07T00:00:00Z", ""),
        ("", None),
        ("2026-12-07T00:00:00", None),
        ("2026-12-07", None),
    ):
        assert _window(api, since, until).status == 400, (since, until)


@requires_postgres
def test_case_7_an_admit_event_is_no_hand_an_update_after_it_is_one(api: Api) -> None:
    """Admission as admitItem records it (SY-DEC-028 (4).4): the item's create entry and its
    `admit` Event by a person. Neither is a hand, in the exit report and the API alike; a
    person's update of the item after admission is still one hand (its entry and Event one)."""
    seed = Seed(api)
    seed.item("admitted-only", STRAIGHT)
    seed.item("updated", STRAIGHT)
    with seed.connect() as conn:
        for item in ("admitted-only", "updated"):
            store.record(
                conn, WS, OPERATOR, "item", item,
                action="create", transition="admit", before=None, after={"id": item},
            )  # fmt: skip
        store.record(
            conn, WS, OPERATOR, "item", "updated",
            action="update", transition="update", before=None, after={"title": "renamed"},
        )  # fmt: skip
        found = report(conn, WS, PROJECT, START, UNTIL)
    reply = hand_actions(api)
    assert reply.status == 200, reply.body
    items = by_id(reply.body)
    assert items["admitted-only"]["hand_count"] == 0
    assert items["updated"]["hand_count"] == 1
    assert [hand["kind"] for hand in items["updated"]["hands"]] == ["operator"]
    reported = {entry["item"]: entry for entry in found["items"]}
    assert reported["admitted-only"]["hands"] == [] and reported["admitted-only"]["hands_off"]
    assert len(reported["updated"]["hands"]) == 1
    assert found["hand_count"] == reply.body["totals"]["hands"] == 1


# --- sy-hand-actions-count-once: one person's request is one hand, whatever records it leaves --
#
# Requests are sent through requestItemChange (POST /items/{id}/requests) on items the workflow
# holds in a decision, as a person sends them; what the workflow then records is recorded through
# the ledger's record step. The count is read through getProjectHandActions.


@pytest.fixture
def asking() -> Iterator[Api]:
    signals = FakeSignals(set())
    holder: dict[str, str] = {}
    kernel = handlers.Kernel(
        {LANE.name: LANE}, FakeStarts(), connect=lambda: psycopg.connect(holder["conninfo"])
    )
    serving = running_api(signal_item=signals, kernel=kernel)
    api = next(serving)
    holder["conninfo"] = api.conninfo
    yield api
    next(serving, None)


_STUCK = {
    "need": "a-different-answer",
    "question": {"state": "fixing", "cause": "outcome", "outcome": "stuck", "action": None,
                 "detail": {}},
}  # fmt: skip
NEW_SPEC = {
    "outcome": "the changed outcome",
    "acceptance": [{"name": "the changed test", "test": "tests/test_changed.py"}],
}


def _connect(api: Api) -> Any:
    return functools.partial(psycopg.connect, api.conninfo)


def _held(api: Api, item: str) -> None:
    """Admit `item` through the API and hold it in a decision, as its workflow would."""
    body = {"id": item, "project_id": PROJECT, "title": item, "lane": LANE.name,
            "repository": "walwarden/app", "spec": SPEC}  # fmt: skip
    reply = api.ws("POST", "/items", "operator", body)
    assert reply.status == 201, reply.body
    assert api.signals is not None
    api.signals.running.add(workflow_id(WS, item))
    enter(_connect(api), item, "admitted")
    enter(_connect(api), item, "escalated", detail=_STUCK)


def _ask(api: Api, item: str, answer: str, **body: Any) -> str:
    """A person's request; the workflow takes it (its decision carries the request). Its id."""
    sent = {"answer": answer, "reason": f"a person answers {answer}", **body}
    reply = api.ws("POST", f"/items/{item}/requests", "operator", sent)
    assert reply.status == 202, reply.body
    rid = str(reply.body["id"])
    request = {"id": rid, "answer": answer, "reason": sent["reason"], "by": {"id": "op"}}
    enter(_connect(api), item, "decision", cause="request", request=request)
    return rid


def _merge(api: Api, item: str) -> None:
    for state in ("fixing", "checking", "reviewing", "merging", "merged"):
        enter(_connect(api), item, state)


def _counted(api: Api) -> Any:
    until = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    reply = _window(api, START.isoformat(), until)
    assert reply.status == 200, reply.body
    with psycopg.connect(api.conninfo) as conn:
        found = report(conn, WS, PROJECT, START, datetime.fromisoformat(until))
    assert found["hand_count"] == reply.body["totals"]["hands"]
    return reply.body


@requires_postgres
def test_count_once_case_1_a_change_spec_request_and_its_amendment_are_one_hand(
    asking: Api,
) -> None:
    _held(asking, "spec-a")
    _ask(asking, "spec-a", "change-spec", spec=NEW_SPEC)
    _merge(asking, "spec-a")
    with psycopg.connect(asking.conninfo) as conn:  # the request left both records
        (amendments,) = conn.execute(
            "SELECT count(*) FROM sortyard.event WHERE object_kind = 'item'"
            " AND object_id = 'spec-a' AND doc->'transition'->>'name' = 'answer'"
        ).fetchone() or (0,)
    assert amendments == 1
    body = _counted(asking)
    spec = by_id(body)["spec-a"]
    assert spec["merged"] is True and spec["hand_count"] == 1
    assert [hand["kind"] for hand in spec["hands"]] == ["request"]
    assert body["totals"] == {"merged": 1, "hands": 1, "hands_per_merged_item": 1.0}


@requires_postgres
def test_count_once_case_2_a_direct_a_continue_and_a_withdraw_are_three(asking: Api) -> None:
    _held(asking, "steered")
    _ask(asking, "steered", "direct")
    enter(_connect(asking), "steered", "fixing")
    enter(_connect(asking), "steered", "escalated", detail=_STUCK)
    _ask(asking, "steered", "continue")
    _merge(asking, "steered")
    _held(asking, "dropped")
    _ask(asking, "dropped", "withdraw")
    enter(_connect(asking), "dropped", "withdrawn")
    body = _counted(asking)
    items = by_id(body)
    assert items["steered"]["hand_count"] == 2 and items["dropped"]["hand_count"] == 1
    assert body["totals"]["hands"] == 3


@requires_postgres
def test_count_once_the_outcome_a_change_spec_a_direct_and_a_withdraw_are_three(
    asking: Api,
) -> None:
    for item, answer, extra in (
        ("spec-b", "change-spec", {"spec": NEW_SPEC}),
        ("steer-b", "direct", {}),
    ):
        _held(asking, item)
        _ask(asking, item, answer, **extra)
        _merge(asking, item)
    _held(asking, "drop-b")
    _ask(asking, "drop-b", "withdraw")
    enter(_connect(asking), "drop-b", "withdrawn")
    body = _counted(asking)
    assert body["totals"] == {"merged": 2, "hands": 3, "hands_per_merged_item": 1.5}


@requires_postgres
def test_count_once_case_3_a_recovery_act_with_no_request_counts_once(api: Api) -> None:
    seed = Seed(api)
    seed.item("recovered", STRAIGHT)
    with seed.connect() as conn:
        # A pipeline-recovery act by a person, recorded only as an item Event: no request.
        store.append_event(conn, WS, OPERATOR, "item", "recovered", "recover",
                           facts={"reason": "unstick the pipeline"})  # fmt: skip
    body = _counted(api)
    recovered = by_id(body)["recovered"]
    assert recovered["hand_count"] == 1
    assert [hand["kind"] for hand in recovered["hands"]] == ["operator"]
    assert body["totals"]["hands"] == 1


@requires_postgres
def test_count_once_case_3_a_standalone_answer_event_with_no_request_counts_once(
    asking: Api,
) -> None:
    # A recovery act recorded only as an item Event named `answer`: no request, no audit entry.
    seed = Seed(asking)
    seed.item("answered-alone", STRAIGHT)
    with seed.connect() as conn:
        store.append_event(conn, WS, OPERATOR, "item", "answered-alone", "answer",
                           facts={"reason": "recover the pipeline"})  # fmt: skip
    # And one beside a change-spec whose amendment names its request: the request is one hand,
    # the standalone `answer` Event (even one shaped as an input write) another.
    _held(asking, "spec-c")
    _ask(asking, "spec-c", "change-spec", spec=NEW_SPEC)
    with seed.connect() as conn:
        store.append_event(conn, WS, OPERATOR, "item", "spec-c", "answer",
                           facts={"version": 9, "changed": ["spec"],
                                  "reason": "a person answers change-spec"})  # fmt: skip
    _merge(asking, "spec-c")
    body = _counted(asking)
    items = by_id(body)
    assert items["answered-alone"]["hand_count"] == 1
    assert [hand["kind"] for hand in items["answered-alone"]["hands"]] == ["operator"]
    assert sorted(hand["kind"] for hand in items["spec-c"]["hands"]) == ["operator", "request"]
    assert body["totals"]["hands"] == 3


_LEGACY: dict[str, Any] = {"ts": "2026-12-07T09:01:00Z", "operator": True, "requested": False,
           "transition": "answer", "_refs": ["audit-log:a-1"], "_id": "evt-1",
           "_facts": {"version": 2, "previous_version": 1, "changed": ["spec"],
                      "reason": "change it"}}  # fmt: skip
_AMEND_AUDIT = {"ts": "2026-12-07T09:01:00Z", "action": "update item", "audit_id": "a-1",
                "id": "x"}  # fmt: skip
_CHANGE_SPEC = {"ts": "2026-12-07T09:01:00Z", "action": "create item_request", "audit_id": "a-2",
                "id": "req-9", "answer": "change-spec", "reason": "change it"}  # fmt: skip


def test_count_once_an_amendment_recorded_before_it_named_its_request_is_that_request() -> None:
    # A change-spec answered before its amendment Event carried `request_id`: the request's
    # audit entry counts it; the amendment (and its own referenced audit entry) adds nothing.
    from sortyard.report.exit_report import hands_of

    hands = hands_of([_LEGACY], [_AMEND_AUDIT, _CHANGE_SPEC])
    assert [hand["kind"] for hand in hands] == ["request"]


@pytest.mark.parametrize(
    "facts, requests",
    [
        ({"reason": "recover"}, []),  # no request, no input written
        (_LEGACY["_facts"], []),  # an input write with no request beside it
        ({"reason": "change it"}, [_CHANGE_SPEC]),  # not an input write
        (_LEGACY["_facts"], [{**_CHANGE_SPEC, "answer": "direct"}]),  # brings no input
        (_LEGACY["_facts"], [{**_CHANGE_SPEC, "reason": "another"}]),  # another request's
        (_LEGACY["_facts"], [{**_CHANGE_SPEC, "ts": "2026-12-07T10:00:00Z"}]),  # long after
    ],
    ids=["bare", "no-request", "no-input", "no-input-answer", "other-reason", "far-apart"],
)
def test_count_once_an_answer_event_no_request_claims_is_a_hand_by_its_own_event(
    facts: dict[str, Any], requests: list[dict[str, Any]]
) -> None:
    from sortyard.report.exit_report import hands_of

    hands = hands_of([{**_LEGACY, "_facts": facts}], [_AMEND_AUDIT, *requests])
    assert sorted(hand["kind"] for hand in hands) == ["operator"] + ["request"] * len(requests)


def test_count_once_one_request_claims_one_amendment() -> None:
    # Two legacy amendments with one request beside them: the request and one hand more; and a
    # request already named by an amendment is claimed by it, not by a legacy one.
    from sortyard.report.exit_report import hands_of

    second = {**_LEGACY, "_id": "evt-2", "_refs": []}
    assert len(hands_of([_LEGACY, second], [_AMEND_AUDIT, _CHANGE_SPEC])) == 2
    named = {**_LEGACY, "_id": "evt-3", "_refs": [],
             "_facts": {**_LEGACY["_facts"], "request_id": "req-9"}}  # fmt: skip
    assert len(hands_of([named, _LEGACY], [_AMEND_AUDIT, _CHANGE_SPEC])) == 2
