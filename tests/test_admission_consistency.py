"""A platform spec whose cases contradict its out-of-scope list is admitted with a warning
(sy-spec-case-scope-contradiction, SORTYARD-278; a warning, never a refusal, since
sy-admission-checks-warn).

An `OUT OF SCOPE` entry names what it excludes as backtick-quoted terms; a `CASE` entry of the
same spec containing one of those terms is warned of as `case-contradicts-scope`, naming
the case and the term, through admitItem and admitBacklogEntry alike. Free text outside
backticks is not compared, and a spec for another runner, or none, is never checked.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from sortyard.api import handlers
from sortyard.kernel import admission, capabilities
from tests.api_harness import Api, FakeStarts, running_api
from tests.pg import requires_postgres

LANE = capabilities.load(capabilities.example_text())
STARTS = FakeStarts()

BASE = {
    "outcome": "the console shows an item's log",
    "acceptance": [{"test": "tests/test_widget.py", "name": "it shows"}],
}
SCOPE = "OUT OF SCOPE (not findings of this item): the `getItemLog` operation; the console."
CONTRADICTING = [
    "CASE 1. The console lists items.",
    "CASE 2. The console reads each item's log through getItemLog.",
    SCOPE,
]
CONSISTENT = [
    "CASE 1. The console lists items.",
    "CASE 2. The console reads each item's log.",
    SCOPE,
]


def platform(cases: list[str], **extra: Any) -> dict[str, Any]:
    return {**BASE, "runner": "platform", "cases": cases, **extra}


def item(iid: str, spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": iid,
        "project_id": "proj-a",
        "title": f"Item {iid}",
        "lane": "example",
        "repository": "example/app",
        "spec": spec,
    }


def contradictions(reply: Any, spec: dict[str, Any]) -> list[str]:
    """The contradictions admission warns of for `spec`, which `reply` admitted."""
    assert reply.status == 201, reply.body
    return [r for r in admission.warnings(spec) if r.startswith("case-contradicts-scope:")]


def item_rows(api: Api) -> int:
    with psycopg.connect(api.conninfo) as conn:
        found = conn.execute("SELECT count(*) FROM sortyard.item").fetchone()
    assert found is not None
    return int(found[0])


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, STARTS))


@requires_postgres
def test_case_1_a_case_quoting_an_excluded_term_is_admitted_with_a_warning(api: Api) -> None:
    spec = platform(CONTRADICTING)
    reply = api.ws("POST", "/items", "operator", item("CON-1", spec))
    found = contradictions(reply, spec)
    assert len(found) == 1, found
    assert "CASE 2" in found[0] and "getItemLog" in found[0]
    # The whole term is found bare, quoted, or at the end of a sentence; one warning per term.
    for iid, wording in (("CON-1b", "`getItemLog`"), ("CON-1c", "(getItemLog).")):
        cases = ["CASE 1. The console lists items.", f"CASE 2. It calls {wording}", SCOPE]
        spec = platform(cases)
        found = contradictions(api.ws("POST", "/items", "operator", item(iid, spec)), spec)
        assert len(found) == 1 and "CASE 2" in found[0] and "getItemLog" in found[0], found
    assert api.ws("GET", "/items/CON-1", "viewer").status == 200


@requires_postgres
def test_case_2_without_the_term_the_spec_is_admitted(api: Api) -> None:
    reply = api.ws("POST", "/items", "operator", item("CON-2", platform(CONSISTENT)))
    assert reply.status == 201, reply.body


@requires_postgres
def test_case_3_unquoted_scope_and_other_runners_are_not_checked(api: Api) -> None:
    unquoted = [
        "CASE 1. The console reads each item's log through getItemLog.",
        "OUT OF SCOPE (not findings of this item): getItemLog; the console.",
    ]
    reply = api.ws("POST", "/items", "operator", item("CON-3", platform(unquoted)))
    assert reply.status == 201, reply.body
    # A CASE that mentions the OUT OF SCOPE heading is not a scope entry: its quoted terms
    # exclude nothing, and it does not stand in for a missing scope entry.
    heading = [
        "CASE 1. `renderScope` prints the OUT OF SCOPE heading of `getItemLog`.",
        "CASE 2. The console reads each item's log through getItemLog.",
        "OUT OF SCOPE (not findings of this item): the console.",
    ]
    reply = api.ws("POST", "/items", "operator", item("CON-6", platform(heading)))
    assert reply.status == 201, reply.body
    only_cases = ["CASE 1. `renderScope` prints the OUT OF SCOPE heading of `getItemLog`."]
    reply = api.ws("POST", "/items", "operator", item("CON-7", platform(only_cases)))
    assert reply.status == 201 and any(
        r.startswith("no-out-of-scope:") for r in admission.warnings(platform(only_cases))
    ), reply.body
    # An excluded term matches as a whole, never inside a longer identifier.
    partial = [
        "CASE 1. The console reads each item's log through `getItemLog` and getItemLogs.",
        "OUT OF SCOPE (not findings of this item): the `getItem` operation.",
    ]
    reply = api.ws("POST", "/items", "operator", item("CON-8", platform(partial)))
    assert reply.status == 201, reply.body
    spec = {**BASE, "cases": CONTRADICTING, "runner": "local-agent"}
    reply = api.ws("POST", "/items", "operator", item("CON-4", spec))
    assert reply.status == 201, reply.body
    # No runner at all is refused (no-runner), never for its cases.
    reply = api.ws("POST", "/items", "operator", item("CON-5", {**BASE, "cases": CONTRADICTING}))
    assert reply.status == 422 and reply.body["reasons"] == [
        "no-runner: the spec names no runner"
    ], reply.body


@requires_postgres
def test_case_4_admitting_from_the_backlog_gives_the_same_warning(api: Api) -> None:
    entry = {
        "id": "con-bl",
        "project_id": "proj-a",
        "title": "Entry con-bl",
        "spec": platform(CONTRADICTING),
        "lane": "example",
    }
    created = api.ws("POST", "/backlog", "operator", entry)
    assert created.status == 201, created.body
    warned = [w for w in created.body["warnings"] if w.startswith("case-contradicts-scope:")]
    assert len(warned) == 1 and "CASE 2" in warned[0] and "getItemLog" in warned[0], warned
    reply = api.ws("POST", "/backlog/con-bl/admit", "operator", {"repository": "example/app"})
    assert reply.status == 201, reply.body
    assert reply.body["entry"]["state"] == "admitted"
    assert reply.body["entry"]["warnings"] == created.body["warnings"]
    assert api.ws("GET", "/items/con-bl", "viewer").status == 200
