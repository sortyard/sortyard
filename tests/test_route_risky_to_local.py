"""A risky platform spec is refused at admission with needs-local-agent (SORTYARD-280), unless
the state table routes risky items into the design workflow (SY-DEC-046).

A `runner: "platform"` spec that holds a doctrine rule (R1-R10: its `holds` list, a `Holds:`
line, or a rule a CASE entry cites as a whole token) or whose `touches` list names credentials,
evidence, the chart or RBAC is refused with one `needs-local-agent` reason per rule or area,
through admitItem and admitBacklogEntry alike; an unknown area is `bad-touches`. Specs for
another runner, or none, are admitted, and so is every such spec under a table where
`admission.designs_risky` holds: the design workflow designs it before any build.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.kernel import admission, capabilities, states
from tests.api_harness import Api, FakeStarts, running_api
from tests.pg import requires_postgres

LANE = capabilities.load(capabilities.example_text())
STARTS = FakeStarts()

BASE = {
    "outcome": "the worker keeps its evidence",
    "acceptance": [{"test": "tests/test_widget.py", "name": "it keeps it"}],
}
SCOPE = "OUT OF SCOPE (not findings of this item): the console."


def platform(cases: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        **BASE,
        "runner": "platform",
        "cases": [*(cases or ["CASE 1. The worker keeps its log."]), SCOPE],
        **extra,
    }


#: The risky specs every case below is run on, by a short name.
HOLDS = platform(holds=["R4"])
TOUCHES = platform(touches=["credentials", "evidence", "chart", "rbac"])
CITES = platform(["CASE 1. The worker keeps its log. Holds: R2, R10"])


def item(iid: str, spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": iid,
        "project_id": "proj-a",
        "title": f"Item {iid}",
        "lane": "example",
        "repository": "example/app",
        "spec": spec,
    }


def refused(reply: Any, prefix: str = "needs-local-agent:") -> list[str]:
    assert reply.status == 422, reply.body
    assert reply.body["reason_code"] == "admission", reply.body
    return [r for r in reply.body["reasons"] if r.startswith(prefix)]


def item_rows(api: Api) -> int:
    with psycopg.connect(api.conninfo) as conn:
        found = conn.execute("SELECT count(*) FROM sortyard.item").fetchone()
    assert found is not None
    return int(found[0])


def follow(api: Api, table: str) -> None:
    body = {"follow": table, "reason": "the acceptance test of sy-route-risky-to-local"}
    made = api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert made.status == 201, made.body


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, STARTS))


@requires_postgres
def test_case_1_a_spec_holding_a_rule_is_refused_naming_it(api: Api) -> None:
    before = item_rows(api)
    found = refused(api.ws("POST", "/items", "operator", item("RL-1", HOLDS)))
    assert len(found) == 1 and "R4" in found[0], found
    two = refused(api.ws("POST", "/items", "operator", item("RL-1b", platform(holds=["R1", "R4"]))))
    assert len(two) == 2 and "R1" in two[0] and "R4" in two[1], two
    # One reason per distinct rule, however often the holds list and the CASE entries repeat it.
    again = platform(["CASE 1. Holds: R4, R4", "CASE 2. It keeps R4."], holds=["R4", "R4, R4"])
    once = refused(api.ws("POST", "/items", "operator", item("RL-1c", again)))
    assert len(once) == 1 and "R4" in once[0], once
    cited = refused(
        api.ws("POST", "/items", "operator", item("RL-1d", platform(["CASE 1. R4, R4"])))
    )
    assert len(cited) == 1 and "R4" in cited[0], cited
    assert item_rows(api) == before
    assert api.ws("GET", "/items/RL-1", "viewer").status == 404
    assert not [s for s in STARTS.started if s[1] in ("RL-1", "RL-1b")]


@requires_postgres
def test_case_2_a_spec_touching_a_risky_area_is_refused_naming_it(api: Api) -> None:
    found = refused(api.ws("POST", "/items", "operator", item("RL-2", TOUCHES)))
    assert len(found) == 4, found
    for area, reason in zip(("credentials", "evidence", "chart", "rbac"), found, strict=True):
        assert area in reason, (area, reason)
    odd = api.ws("POST", "/items", "operator", item("RL-2b", platform(touches=["the console"])))
    bad = refused(odd, "bad-touches:")
    assert len(bad) == 1 and "the console" in bad[0], odd.body
    assert not refused(odd)
    assert api.ws("GET", "/items/RL-2", "viewer").status == 404


@requires_postgres
def test_case_3_a_case_citing_a_rule_as_a_whole_token_is_refused(api: Api) -> None:
    found = refused(api.ws("POST", "/items", "operator", item("RL-3", CITES)))
    assert len(found) == 2 and "R2" in found[0] and "R10" in found[1], found
    lookalike = platform(
        [
            "CASE 1. It reads R11, R1x and XR2 and the R4beta field.",
            "CASE 2. It reads R4\u03b2, \u03b2R2, R3\u0663, R5\u0301 and R6_x.",
        ]
    )
    reply = api.ws("POST", "/items", "operator", item("RL-3b", lookalike))
    assert reply.status == 201, reply.body
    # Only CASE entries, holds and touches are read: a Holds: line anywhere else is not.
    elsewhere = platform(
        ["Holds: R4", "CASE 1. The worker keeps its log."],
        outcome="the worker keeps its evidence\nHolds: R4",
        notes={"text": "Holds: R1, R2"},
    )
    reply = api.ws("POST", "/items", "operator", item("RL-3c", elsewhere))
    assert reply.status == 201, reply.body


@requires_postgres
def test_case_4_other_runners_are_admitted(api: Api) -> None:
    for n, spec in enumerate((HOLDS, TOUCHES, CITES)):
        other = {k: v for k, v in spec.items() if k != "runner"}
        local = {**other, "runner": "local-agent"}
        reply = api.ws("POST", "/items", "operator", item(f"RL-4l{n}", local))
        assert reply.status == 201, reply.body
        # No runner at all takes the lane's default, platform (sy-runner-defaults-from-lane),
        # and is refused as a platform spec would be: never routed.
        reply = api.ws("POST", "/items", "operator", item(f"RL-4n{n}", other))
        assert reply.status == 422, reply.body
        assert {r.split(":")[0] for r in reply.body["reasons"]} == {"needs-local-agent"}


@requires_postgres
def test_case_5_admitting_from_the_backlog_gives_the_same_refusal(api: Api) -> None:
    entry = {
        "id": "rl-bl",
        "project_id": "proj-a",
        "title": "Entry rl-bl",
        "spec": HOLDS,
        "lane": "example",
    }
    created = api.ws("POST", "/backlog", "operator", entry)
    assert created.status == 201, created.body
    before = api.ws("GET", "/backlog/rl-bl", "viewer").body
    rows = item_rows(api)
    reply = api.ws("POST", "/backlog/rl-bl/admit", "operator", {"repository": "example/app"})
    found = refused(reply)
    assert len(found) == 1 and "R4" in found[0], reply.body
    after = api.ws("GET", "/backlog/rl-bl", "viewer").body
    assert after == before and after["state"] == "open"
    assert item_rows(api) == rows
    assert api.ws("GET", "/items/rl-bl", "viewer").status == 404
    assert not [s for s in STARTS.started if s[1] == "rl-bl"]


@requires_postgres
def test_case_6_under_the_design_workflow_risky_specs_are_admitted(api: Api) -> None:
    assert admission.designs_risky(states.load(states.design_stage_text()))
    follow(api, "design-stage")
    try:
        for n, spec in enumerate((HOLDS, TOUCHES, CITES)):
            reply = api.ws("POST", "/items", "operator", item(f"RL-6-{n}", spec))
            assert reply.status == 201, reply.body
        entry = {"id": "rl-bl6", "project_id": "proj-a", "title": "E", "spec": HOLDS}
        assert api.ws("POST", "/backlog", "operator", {**entry, "lane": "example"}).status == 201
        reply = api.ws("POST", "/backlog/rl-bl6/admit", "operator", {"repository": "example/app"})
        assert reply.status == 201, reply.body
    finally:
        follow(api, "default")
    # Back on a table that builds at once, the same spec is refused again.
    assert refused(api.ws("POST", "/items", "operator", item("RL-6-back", HOLDS)))
