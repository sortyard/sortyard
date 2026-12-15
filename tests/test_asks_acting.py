"""Acceptance (sy-hiccups-recheck-asks, CASE 9): each open ask says who acts.

A person reading a project's open asks (listProjectAsks) sees, per ask, `acting`:
`needs-intervention` when the escalated question is a fault the factory or its lead clears (a
review of a fix's diff that held, unanswered-after-fix; a fixer's unrelated-failure), and
`person-must-answer` when only a person's choice answers it (the planning stage's unknown-need:
add-to-set, re-scope or proceed).

The item workflow, the engine (its test server), the ledger, the database and the API service are
real (tests/test_decision_answers.py's `answered`); only the owners are scripted, with replies in
the shapes the worker gives them.
"""

from __future__ import annotations

from typing import Any

from tests.api_harness import Api
from tests.pg import requires_postgres
from tests.test_decision_answers import A, answered, found

pytestmark = requires_postgres


def read_asks(api: Api) -> Any:
    """A person reads the asks again (no answer is sent)."""
    return api.ws("GET", "/projects/proj-a/asks", "viewer")


def acting(item: str, script: dict[str, list[Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run `item` on the owners' `script` until it is escalated; its open ask and question."""
    ran = answered(item, script, read_asks, "escalated")
    (ask,) = [a for a in ran["asks"] if a["item_id"] == item]
    return ask, ran["question"]


def test_an_item_held_after_its_fix_needs_intervention() -> None:
    held = {
        "head": A,
        "rule": "fix-diff-review",
        "findings": [found("leak", "security")],
        "fix_diff": {"earlier": 1, "answered": [0], "unanswered": []},
    }
    ask, question = acting(
        "held-a",
        {
            "checking": [{"outcome": "green", "detail": {"head": A}}],
            "reviewing": [{"outcome": "unanswered-after-fix", "detail": held}],
        },
    )
    assert ask["state"] == "escalated", ask
    assert ask["acting"] == "needs-intervention", ask
    assert "recheck" in question["answers"], question
    assert ask["reason"] == "person-must-answer"  # the state's reason text is unchanged


def test_an_item_whose_fixer_answered_unrelated_failure_needs_intervention() -> None:
    red = {"head": A, "finding": "check test failed", "failed": ["test"], "output": "boom"}
    ask, _ = acting(
        "unrelated-a",
        {
            "checking": [{"outcome": "red", "detail": red}],
            "fixing-checks": [
                {"outcome": "unrelated-failure", "detail": {"head": A, "reason": "red on main"}}
            ],
        },
    )
    assert ask["state"] == "escalated", ask
    assert ask["acting"] == "needs-intervention", ask


def test_an_item_escalated_on_an_unknown_need_is_a_persons_to_answer() -> None:
    need = {"needs": ["service:metrics-api"], "reason": "the lane file does not declare it"}
    ask, question = acting("need-a", {"planning": [{"outcome": "unknown-need", "detail": need}]})
    assert ask["state"] == "escalated", ask
    assert ask["acting"] == "person-must-answer", ask
    assert {"add-to-set", "re-scope", "proceed"} <= set(question["answers"]), question
