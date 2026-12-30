"""A review state's failure route may not reach a merge adapter on the legacy merge path (R9).

sy-review-failure-route-legacy-merge (the Codex review of PR #364): at rules level 9 or later a
merge is bound to the head the last review gave its verdict on only where the merge-adapter
state's own next takes `unreviewed`. A reviewing state whose default (its failure route) leads,
through any states, to a merge adapter that does not would merge a head no review approved. The
check and adoption refuse such a table, naming the adapter, the outcome it must take and one
route that reaches it; the shipped default table passes and is adopted unchanged.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from sortyard import definitions
from sortyard.kernel import states
from tests.api_harness import Api, running_api
from tests.old_tables import HELD_TEXT
from tests.pg import requires_postgres

BASE = "/definitions/state-table"
SHIPPED = HELD_TEXT  # whose decision still sends a waived hold on to the checks

LEGACY_MERGE = """
[states.legacy-merge]
owner = "merge-adapter"
limit = "30m"
default = { retry = 3, then = "decision", action = "update-branch" }
reason = "merge-in-progress"
next = { merged = "merged", conflict = "fixing", moved = "checking-after-fix" }
"""


def _legacy_route_table() -> str:
    """The shipped level-9 table with no refused transition, its merging state still bound to
    the reviewed head, but reviewing's failure route (default.then) going to
    checking-after-fix, whose green leads to a merge adapter whose next omits unreviewed."""
    text = SHIPPED.replace(', refused = "decision" }', " }").replace("\nrefused = [", "\n# [")
    assert "refused" not in text.split("[states.reviewing]")[1].split("[states.")[0]
    reviewing = 'default = { retry = 2, then = "decision", action = "review-failed" }'
    assert text.count(reviewing) == 1
    text = text.replace(
        reviewing, 'default = { retry = 2, then = "checking-after-fix", action = "review-failed" }'
    )
    green = (
        'next = { green = "merging", red = "fixing", dependency-unavailable = "waiting-after-fix"'
    )
    assert text.count(green) == 1
    text = text.replace(green, green.replace('"merging"', '"legacy-merge"'))
    at = text.index("\n[states.waiting]")
    text = text[:at] + "\n" + LEGACY_MERGE + text[at:]
    assert 'unreviewed = "reviewing"' in text  # merging is unchanged, and compliant
    assert "\nversion = 9\n" in text
    return text


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api()


def _versions(api: Api) -> list[dict[str, object]]:
    listed = api.ws("GET", f"{BASE}/versions", "viewer")
    assert listed.status == 200, listed.body
    return list(listed.body["items"])


def test_case_1_a_failure_route_to_a_legacy_merge_is_rejected_at_check() -> None:
    """CASE 1 at check: no record, and exactly one diagnostic naming the route."""
    text = _legacy_route_table()
    states.load(text)  # the loader itself takes it: only the R9 rule refuses it
    errors, record = definitions.check(definitions.STATE_TABLE, text)
    assert record is None
    assert len(errors) == 1, errors
    (error,) = errors
    for word in (
        "reviewing",
        "default.then",
        "checking-after-fix",
        "green",
        "legacy-merge",
        "unreviewed",
    ):
        assert word in error, (word, error)


@pytest.mark.parametrize("token", states.RESOLVED)
def test_case_1_the_witness_never_follows_a_resolved_decision_target(token: str) -> None:
    """CASE 1, its witness: a decision answer the workflow resolves (`@origin`, `@asked`,
    `@fix`) is never followed as a transition, even where a declared state bears its name. Here
    the initial state is named after it and leads to the legacy merge in one step, so following
    decision's answer to it would report a route the item never takes; the witness is the
    named one through waive and checking-after-fix."""
    text = _legacy_route_table().replace(
        'then = "checking-after-fix", action = "review-failed"',
        'then = "decision", action = "review-failed"',
    )
    text = text.replace('next = { closed = "planning" }', 'next = { closed = "admitted" }')
    planning = '[states.planning]\ninitial = true\nowner = "dependency-planner"\nslot = "release"\n'
    assert text.count(planning) == 1
    text = text.replace(
        planning, f'[states."{token}"]\ninitial = true\nowner = "dependency-planner"\n'
    )
    text = text.replace('prerequisite = "admitted"', 'prerequisite = "legacy-merge"')
    assert "planning" not in [line.strip('"') for line in text.split('"')]
    assert states.load(text).initial == token
    errors, record = definitions.check(definitions.STATE_TABLE, text)
    assert record is None
    assert len(errors) == 1, errors
    assert errors[0].endswith(
        "reviewing -default.then-> decision -waive-> checking-after-fix -green-> legacy-merge"
    ), errors[0]


@requires_postgres
def test_case_1_a_failure_route_to_a_legacy_merge_is_rejected_at_adoption(api: Api) -> None:
    """CASE 1 at adoption: 422 with exactly the check's errors, and nothing adopted."""
    text = _legacy_route_table()
    errors, _ = definitions.check(definitions.STATE_TABLE, text)
    before = _versions(api)
    refused = api.ws(
        "POST", f"{BASE}/versions", "operator", {"text": text, "reason": "legacy route"}
    )
    assert refused.status == 422, refused.body
    assert refused.body["errors"] == errors, refused.body
    assert _versions(api) == before


@requires_postgres
def test_case_2_the_shipped_default_table_passes_and_is_adopted(api: Api) -> None:
    """CASE 2: the exact shipped text checks clean, is adopted, and reads back byte for byte."""
    errors, record = definitions.check(definitions.STATE_TABLE, SHIPPED)
    assert errors == [] and record is not None, errors
    made = api.ws("POST", f"{BASE}/versions", "operator", {"text": SHIPPED, "reason": "shipped"})
    assert made.status == 201, made.body
    got = api.ws("GET", f"{BASE}/versions/{made.body['version']}", "viewer")
    assert got.status == 200, got.body
    assert got.body["text"] == SHIPPED
