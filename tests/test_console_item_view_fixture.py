"""The fake API the console's item view test answers with (console/src/views/runtime.test.tsx,
sy-console-view-chain-v2) is held to the served contract: each answer is a valid 200 of its read
in spec/openapi.json, so the view is tested against what the API can serve, not a looser shape."""

from __future__ import annotations

import itertools
import json
import pathlib
from datetime import datetime
from typing import Any

import pytest

from tests.fake_kernel_api import Contract

FIXTURE = (
    pathlib.Path(__file__).resolve().parent.parent / "console/src/views/item-view.fixture.json"
)
ANSWERS = json.loads(FIXTURE.read_text())


@pytest.mark.parametrize("operation", sorted(ANSWERS))
def test_each_answer_of_the_item_views_fake_api_is_a_valid_served_reply(operation: str) -> None:
    contract = Contract()
    errors = contract.response_errors(
        contract.operation(operation), 200, "application/json", ANSWERS[operation]
    )
    assert errors == [], errors


def test_the_fake_api_answers_every_read_the_item_view_binds() -> None:
    from sortyard.console import views

    bound = {b["operation"] for b in views.builtin_views()["item"]["spec"]["bindings"]}
    assert bound == set(ANSWERS)


# What the real reads derive, held on the fake (sy-console-acceptance-real-contract CASE 1): a
# fake valid against the schema could still serve what the API never would (a reason no state
# has, a verdict on a stay listItemRuns gives none, a pull request in a detail it withholds).

STAYS = ANSWERS["listItemRuns"]["items"]


def _states() -> dict[str, Any]:
    import tomllib

    path = pathlib.Path(__file__).resolve().parent.parent / "src/sortyard/kernel/item_states.toml"
    states: dict[str, Any] = tomllib.loads(path.read_text())["states"]
    return states


def test_each_stay_has_its_states_reason_owner_and_kind_in_the_default_table() -> None:
    states = _states()
    for stay in STAYS:
        state = states[stay["state"]]
        assert stay["reason"] == state["reason"], stay["sequence"]
        assert stay["owner"] == state.get("owner"), stay["sequence"]
    assert [s["sequence"] for s in STAYS] == list(range(1, len(STAYS) + 1))
    for before, stay in itertools.pairwise(STAYS):
        assert stay["from_state"] == before["state"]
        assert stay["entered_at"] == before["left_at"]
    # A pull request and its checks are what the lane's GitHub adapters (sortyard.lane.github:
    # the CI adapter's and the merge adapter's outcomes) record, on the stay that outcome began.
    github = {"ci-adapter", "merge-adapter"}
    for before, stay in itertools.pairwise(STAYS):
        if {"pull", "checks"} & set(stay["detail"]):
            assert stay["cause"] == "outcome" and before["owner"] in github, stay["sequence"]
    assert not {"pull", "checks"} & set(STAYS[0]["detail"])
    assert [s["left_at"] is None for s in STAYS] == [False] * (len(STAYS) - 1) + [True]


def _at(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_each_detail_is_one_the_reads_serve_and_each_verdict_the_one_listitemruns_gives() -> None:
    from sortyard.api.handlers import finding_rounds, redacted

    for stay in STAYS:
        assert redacted(stay["detail"]) == stay["detail"], stay["sequence"]
    assert redacted(ANSWERS["getItem"]["detail"]) == ANSWERS["getItem"]["detail"]
    # listItemRuns' verdicts and getItemFindings' rounds, read as the handlers read them: from
    # the stored rows, whose times are timestamps (served in ISO 8601, `Z` or `+00:00` alike).
    rows = [{**s, "left_at": _at(s["left_at"]), "entered_at": _at(s["entered_at"])} for s in STAYS]
    rounds = [{**r, "at": _at(r["at"])} for r in finding_rounds(rows)]
    verdicts = {r["sequence"]: r["verdict"] for r in rounds if "verdict" in r}
    assert [s["verdict"] for s in STAYS] == [verdicts.get(s["sequence"]) for s in STAYS]
    known = [r["open"] for r in rounds if r["open"] is not None]
    served = ANSWERS["getItemFindings"]
    assert {**served, "rounds": [{**r, "at": _at(r["at"])} for r in served["rounds"]]} == {
        "item_id": ANSWERS["getItem"]["id"],
        "open": known[-1] if known else None,
        "words": "withheld",
        "rounds": rounds,
    }


def test_the_header_is_the_current_stay_and_the_eval_runs_are_the_items() -> None:
    item, current = ANSWERS["getItem"], STAYS[-1]
    for key in ("state", "state_kind", "owner", "limit", "reason", "entered_at", "detail"):
        assert item[key] == current[key], key
    assert item["owner"] is not None
    runs = ANSWERS["listEvalRuns"]["items"]
    assert runs and all(r["subject_ref"] == item["id"] for r in runs)
    assert len({r["id"] for r in runs}) == len(runs)
