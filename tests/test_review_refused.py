"""A review Codex refuses to do ends `refused`; the table retries it once, then asks a person.

sy-review-refusal-outcome (SORTYARD-288; ANALYSIS-2026-12-09: Codex flagged a review prompt as a
possible cybersecurity risk, and it passed when a person asked again). The review agent exits
76 with `{"refused":{"reason":...}}` last on its attested output; the worker entry point reports
`{"outcome":"refused","head":..,"reason":..}`; the shipped table sends it to `decision`, whose
default answers `resume` (one more review of the same head) and, on a second refusal straight
after, `escalate`. A refusal is never an approval and records no finding. An item pinned to a
table whose reviewing state names no `refused` gets what a failed review gets.

Our code runs real throughout: the worker entry point, the kernel service, the lane and the
shipped table; Kubernetes and GitHub are the strict fakes.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import pathlib
import re
from collections.abc import Callable
from typing import Any

import pytest

from sortyard import definitions
from sortyard.kernel.states import shipped
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

ENDED = {"merged", "escalated", "withdrawn"}
WHY = "This content was flagged for possible cybersecurity risk. Try rephrasing the request."


async def _run(
    tmp_path: pathlib.Path,
    refusals: int,
    check: Callable[[World, list[str]], None],
    adopted: str | None = None,
) -> None:
    actions = {"build": "commit:feature.txt", "review": f"review-refuse:{refusals}:{WHY}"}
    async with world(tmp_path, adopted=adopted, actions=actions) as w:
        admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
        assert admitted.status == 201, admitted.body
        service = Service(w)
        try:
            await drive(w, service, lambda: w.states().get("ITEM-1") in ENDED, "ITEM-1 ended")
        finally:
            await service.kill()
        check(w, w.path("ITEM-1"))
        w.verify()


def _reviews(w: World) -> list[str]:
    """The head each review Job was dispatched for, in order."""
    return [str(b.get("head")) for b in w.ran if b["mode"] == "review"]


def _moves(w: World) -> list[dict[str, object]]:
    """Each move of ITEM-1: where from and to, its cause and its outcome."""
    return [{**event["facts"], **event["transition"]} for event in w.timeline("ITEM-1")]


def _questions(w: World) -> list[dict[str, Any]]:
    """The questions the decision answered for ITEM-1, from the ledger."""
    with w.connect() as conn:
        docs = [row[0] for row in conn.execute("SELECT doc FROM sortyard.event").fetchall()]
    return [
        doc["facts"]["decision"]["question"]
        for doc in docs
        if doc.get("object", {}).get("id") == "ITEM-1"
        and isinstance((doc.get("facts") or {}).get("decision"), dict)
    ]


def _no_finding_recorded(w: World) -> None:
    with w.connect() as conn:
        rows = conn.execute(
            "SELECT state, detail FROM sortyard.item_run WHERE item_id = 'ITEM-1'"
        ).fetchall()
    assert not any(state == "fixing" for state, _ in rows), rows
    for state, detail in rows:
        if state == "reviewing":
            assert not (detail or {}).get("findings"), detail


@requires_postgres
def test_a_refused_review_is_retried_once_for_the_same_head_and_then_merges(
    tmp_path: pathlib.Path,
) -> None:
    """CASES 4 and 6: one refusal goes to the decision, which answers resume itself: a second
    review Job for the same head, which approves, and the item merges. The history names the
    outcome `refused` and its reason; no finding is recorded and no fix is run."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        at = path.index("reviewing")
        assert path[at : at + 4] == ["reviewing", "decision", "reviewing", "merging"], path
        reviews = _reviews(w)
        assert len(reviews) == 2 and reviews[0] == reviews[1], reviews
        assert not [b for b in w.ran if b["mode"] == "fix"]
        moves = _moves(w)
        (refused,) = [m for m in moves if m.get("outcome") == "refused"]
        assert refused["to"] == "decision", refused
        (answered,) = [m for m in moves if m.get("from") == "decision"]
        assert answered["to"] == "reviewing", answered
        assert "resume" in json.dumps(answered), answered
        # The question the decision answered, as the ledger keeps it (item reads withhold
        # stored reasons, audit S1): the outcome refused, the reviewed head and Codex's words.
        (asked,) = _questions(w)
        assert asked["outcome"] == "refused", asked
        assert asked["detail"] == {"head": reviews[0], "reason": WHY}, asked
        # Codex's words are data of the question, never part of the next review's brief.
        # (The test agent's own command line, `agent`, holds the words it plays.)
        briefs = [{k: v for k, v in b.items() if k != "agent"} for b in w.ran]
        assert WHY not in json.dumps([b for b in briefs if b["mode"] == "review"])
        _no_finding_recorded(w)

    asyncio.run(_run(tmp_path, 1, check))


@requires_postgres
def test_a_second_refusal_straight_after_the_resume_goes_to_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """CASES 5 and 6: a refusal again after the resume is not resumed a second time: the item
    is escalated, never merging, and the person is offered the decision's refused answers."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated", path
        assert "merging" not in path and "fixing" not in path, path
        assert path.count("reviewing") == 2, path
        reviews = _reviews(w)
        assert len(reviews) == 2 and reviews[0] == reviews[1], reviews
        outcomes = [m.get("outcome") for m in _moves(w)]
        assert outcomes.count("refused") == 2, outcomes
        body = w.api.ws("GET", "/items/ITEM-1", "viewer").body
        answers = list(shipped().states["decision"].answers["refused"])
        assert answers == [
            "continue", "direct", "change-spec", "re-scope", "restart", "withdraw", "wait"
        ]  # fmt: skip
        assert body["question"] == {"cause": "refused", "answers": answers}, body
        _no_finding_recorded(w)

    asyncio.run(_run(tmp_path, 5, check))


@requires_postgres
def test_a_table_with_no_refused_route_takes_a_refusal_as_a_failed_review(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 7: the shipped table with `refused` taken out of reviewing (an item pinned to a
    table before this one): a refused review ends as a failed one does, by the owner-failed
    route to the decision, never merging and never naming the refusal as its outcome."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    older = text.replace(', refused = "decision" }', " }").replace("\nrefused = [", "\n# [")
    assert older != text and 'refused = "decision"' not in older

    def check(w: World, path: list[str]) -> None:
        assert "merging" not in path and "fixing" not in path, path
        moves = _moves(w)
        assert not [m for m in moves if m.get("outcome") == "refused"], moves
        (left,) = [m for m in moves if m.get("from") == "reviewing"][:1]
        assert left["to"] == "decision", left
        assert left.get("cause") == "owner-failed", left
        _no_finding_recorded(w)

    asyncio.run(_run(tmp_path, 5, check, adopted=older))


@requires_postgres
def test_a_table_taking_refused_gets_it_whatever_other_routes_its_reviewing_names(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 4 on an adopted table whose reviewing state names `refused` but not
    `unanswered-after-fix` (so its stay is sent no list of outcomes): the workflow checks the
    pinned table itself, and the refusal reaches the decision as `refused`, with its reason."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    route = ' unanswered-after-fix = "decision",'
    adopted = text.replace(route, "", 1)
    assert adopted != text and 'refused = "decision" }' in adopted

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        (refused,) = [m for m in _moves(w) if m.get("outcome") == "refused"]
        assert refused["to"] == "decision" and refused.get("cause") != "owner-failed", refused
        (asked,) = _questions(w)
        assert asked["outcome"] == "refused" and asked["detail"]["reason"] == WHY, asked
        _no_finding_recorded(w)

    asyncio.run(_run(tmp_path, 1, check, adopted=adopted))


@requires_postgres
def test_a_refusal_on_a_reviewing_state_without_review_rules_never_reaches_the_merge_adapter(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 6 on an adopted table whose reviewing state has no optional `review` rules: the lane
    still runs review Jobs there, and a refusal arriving goes to the decision as `refused`, never
    straight to merging; only the next review's approval leads the item on to merge."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    start = text.index("[states.reviewing]")
    meta = text.index("\nreview = { blocking", start)
    adopted = text[:meta] + text[text.index("\n", meta + 1) :]
    assert adopted.count("\nreview = { blocking") == text.count("\nreview = { blocking") - 1

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        at = path.index("reviewing")
        assert path[at : at + 4] == ["reviewing", "decision", "reviewing", "merging"], path
        (refused,) = [m for m in _moves(w) if m.get("outcome") == "refused"]
        assert refused["to"] == "decision", refused
        _no_finding_recorded(w)

    asyncio.run(_run(tmp_path, 1, check, adopted=adopted))


@pytest.mark.parametrize(
    "outcome", ["refused", "capacity", "moved", "unrunnable", "result-unreadable", "findings"]
)
def test_no_review_outcome_but_approved_may_lead_to_the_merge_adapter(outcome: str) -> None:
    """CASE 6 at adoption: a table whose reviewing state sends a refusal (or any way a review
    ends other than an approval) to the merge adapter is refused, its merging state's
    `unreviewed` route taken out or not: the adapter would merge a head no review approved."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    start = text.index("[states.reviewing]")
    line = text.index("\nnext = {", start)
    end = text.index("}", line)
    routes = text[line:end]
    meta = text.index("\nreview = { blocking", start)
    for unreviewed, metadata in itertools.product((True, False), (True, False)):
        table = text[:line] + re.sub(rf'\b{outcome} = "\w+"', f'{outcome} = "merging"', routes)
        table += text[end:]
        if not unreviewed:
            table = table.replace(', unreviewed = "reviewing" }', " }")
        if not metadata:  # reviewing without its optional review rules still runs review Jobs
            table = table[:meta] + table[table.index("\n", meta + 1) :]
            assert "review = { blocking" not in table[start : table.index("[states.", start + 1)]
        assert table.count(f'{outcome} = "merging"') == 1
        errors, record = definitions.check(definitions.STATE_TABLE, table)
        assert record is None, (outcome, unreviewed, metadata)
        assert any("only approved leads to the merge adapter" in e for e in errors), errors
    errors, record = definitions.check(definitions.STATE_TABLE, text)
    assert record is not None, errors
    bare = text[:meta] + text[text.index("\n", meta + 1) :]
    errors, record = definitions.check(definitions.STATE_TABLE, bare)
    assert record is not None, errors


@requires_postgres
@pytest.mark.parametrize("route", ["merging", "checking-after-fix"])
def test_a_pin_made_before_the_merge_route_check_never_merges_a_refusal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """CASE 6 (R9) on an item pinned before adoption refused merge routes out of a review: its
    pinned reviewing state sends `refused` to merging, or to checking-after-fix, whose green
    check leads to merging; and its merging state has no `unreviewed` route back, so the merge
    adapter would take the refused head as reviewed. The lane checks, over the whole pinned
    table, that the refusal's route cannot reach merging before a fresh review: one that can
    ends the stay as a failed review does, so the refusal never reaches the merge adapter."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    older = text.replace(', refused = "decision" }', f', refused = "{route}" }}')
    older = older.replace(', unreviewed = "reviewing" }', " }")
    assert older.count(f'refused = "{route}"') == 1 and 'unreviewed = "reviewing"' not in older
    assert definitions.check(definitions.STATE_TABLE, older)[1] is None  # refused today
    # Adopted and pinned as a release before the check did: no state is the merge adapter's,
    # and no route is followed further than its first state.
    monkeypatch.setattr(definitions, "MERGE_OWNER", "no-such-owner")
    monkeypatch.setattr(definitions, "merge_reachable", lambda *_: False)
    assert definitions.check(definitions.STATE_TABLE, older)[1] is not None

    def check(w: World, path: list[str]) -> None:
        with w.connect() as conn:
            row = conn.execute(
                "SELECT table_record FROM sortyard.item_pin WHERE item_id = 'ITEM-1'"
            ).fetchone()
        assert row is not None
        pinned = row[0]
        assert shipped().states["reviewing"].next["refused"] == "decision"
        assert "refused" in json.dumps(pinned) and '"unreviewed"' not in json.dumps(pinned)
        assert "merging" not in path and path[-1] != "merged", path
        assert path.index("checking") < path.index("reviewing"), path  # its check was green
        moves = _moves(w)
        assert not [m for m in moves if m.get("outcome") == "refused"], moves
        assert not [m for m in moves if m.get("to") == "merging"], moves
        (left,) = [m for m in moves if m.get("from") == "reviewing"][:1]
        assert left["to"] == "decision" and left.get("cause") == "owner-failed", left
        _no_finding_recorded(w)

    asyncio.run(_run(tmp_path, 5, check, adopted=older))


@pytest.mark.parametrize("route", ["checking-after-fix", "fixing", "waiting-after-fix"])
def test_a_table_whose_refused_route_can_reach_merging_by_any_path_is_not_adopted(
    route: str,
) -> None:
    """CASE 6 (R9): adoption holds a table to the lane's rule. A refusal whose route reaches
    merging by any path (a green check after a fix, a fix and its check, a wait that returns to
    them) before a fresh review is refused; the shipped route, the decision whose own answers
    resume the review or ask a person, is adopted."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    assert definitions.check(definitions.STATE_TABLE, text)[1] is not None
    other = text.replace(', refused = "decision" }', f', refused = "{route}" }}')
    assert other.count(f'refused = "{route}"') == 1
    errors, record = definitions.check(definitions.STATE_TABLE, other)
    assert record is None and any("'refused'" in e and "merging" in e for e in errors), errors
