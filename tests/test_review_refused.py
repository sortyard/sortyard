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
from psycopg.types.json import Jsonb

from sortyard import definitions
from sortyard.kernel import item, states
from sortyard.kernel import policy as policies
from sortyard.kernel.states import load, shipped
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

ENDED = {"merged", "escalated", "withdrawn"}
WHY = "This content was flagged for possible cybersecurity risk. Try rephrasing the request."


async def _run(
    tmp_path: pathlib.Path,
    refusals: int,
    check: Callable[[World, list[str]], None],
    adopted: str | None = None,
    policy: str = "",
    saved: str | None = None,
) -> None:
    actions = {"build": "commit:feature.txt", "review": f"review-refuse:{refusals}:{WHY}"}
    async with world(tmp_path, adopted=adopted, actions=actions) as w:
        if policy:  # adopted before the item, which pins it: the shipped rules after these
            shipped_policy = policies.shipped_text()
            at = shipped_policy.index("\n[[rules]]") + 1
            text = shipped_policy[:at] + policy.lstrip() + "\n" + shipped_policy[at:]
            body = {"text": text, "reason": "a policy that answers a refusal itself"}
            reply = w.api.ws("POST", "/definitions/decision-policy/versions", "operator", body)
            assert reply.status == 201, reply.body
        if saved is not None:
            _seed_pin(w, saved)
        admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
        assert admitted.status == 201, admitted.body
        service = Service(w)
        try:
            await drive(w, service, lambda: w.states().get("ITEM-1") in ENDED, "ITEM-1 ended")
        finally:
            await service.kill()
        check(w, w.path("ITEM-1"))
        w.verify()


def _seed_pin(w: World, saved: str) -> None:
    """`saved`: a table an item was pinned to before the rules of today (`item.merge_bound` at
    adoption, sy-review-failure-route-legacy-merge) were in force. Today's check refuses it,
    so it is never adopted: its table record, and the decision policy the workspace has, are
    committed to ITEM-1's pin before the item is admitted, which reads the pin back as an
    earlier, unfinished admission left it. The validator stays active throughout."""
    assert definitions.check(definitions.STATE_TABLE, saved)[1] is None  # refused today
    table = load(saved)
    with w.connect() as conn:
        found = {kind: definitions.resolve(conn, WS, kind, None) for kind in definitions.PINNED}
        conn.execute(
            "INSERT INTO sortyard.item_pin (workspace_id, item_id, definitions, table_record,"
            " merged_states, decision_policy) VALUES (%s, %s, %s, %s, %s, %s)",
            (
                WS,
                "ITEM-1",
                Jsonb({kind: d.ref() for kind, d in found.items()}),
                Jsonb(states.to_record(table)),
                list(states.merged_states(table)),
                Jsonb(dict(found[definitions.DECISION_POLICY].record)),
            ),
        )
        conn.commit()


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
        # The resumed review is the plain retry (sy-plain-retry-fresh-review): its approval is no
        # verdict, so a normal review of the same head follows, and its approval merges.
        assert path[at : at + 5] == [
            "reviewing", "decision", "reviewing", "reviewing", "merging"
        ], path  # fmt: skip
        reviews = _reviews(w)
        assert len(reviews) == 3 and len(set(reviews)) == 1, reviews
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
        assert path[at : at + 5] == [
            "reviewing", "decision", "reviewing", "reviewing", "merging"
        ], path  # fmt: skip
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


# An automatic answer, for a refusal, that sends the item to its checks and on to merge: the
# waive route through checking-after-fix. Only a refused outcome could ever match it.
WAIVE_REFUSALS = """
[[rules]]
state = "reviewing"
cause = "outcome"
outcome = "refused"
answer = "waive"
reverse = "Send the item a decision request with a different answer."
"""


@requires_postgres
@pytest.mark.parametrize("outcomes", ["sent", "none"])
def test_an_old_pin_takes_a_refusal_as_a_failed_review_whatever_its_routes_and_policy(
    tmp_path: pathlib.Path, outcomes: str
) -> None:
    """CASE 6 and 7 (R9) on an item pinned to a table from before this change: its reviewing
    state declares no `refused`, its decision waives to checking-after-fix, its merging state
    has no `unreviewed` route back (so the merge adapter would take a green head as reviewed),
    and the decision policy answers a refusal `waive`. The stay is sent its outcomes (the table
    names `unanswered-after-fix`) or none at all. Either way the refusal ends the stay as
    owner-failed, as before this change: no `refused` outcome, so the policy's answer for one
    is never applied and the item never reaches checking-after-fix or merging."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    older = text.replace(', refused = "decision" }', " }").replace("\nrefused = [", "\n# [")
    older = older.replace(', unreviewed = "reviewing" }', " }")
    if outcomes == "none":
        older = older.replace(' unanswered-after-fix = "decision",', "", 1)
    assert 'refused = "' not in older and 'unreviewed = "reviewing"' not in older
    assert 'waive = "checking-after-fix"' in older

    def check(w: World, path: list[str]) -> None:
        assert "merging" not in path and "checking-after-fix" not in path, path
        assert path[-1] != "merged", path
        moves = _moves(w)
        assert not [m for m in moves if m.get("outcome") == "refused"], moves
        assert "waive" not in json.dumps([m for m in moves if m.get("from") == "decision"])
        (left,) = [m for m in moves if m.get("from") == "reviewing"][:1]
        assert left["to"] == "decision" and left.get("cause") == "owner-failed", left
        assert all(q.get("outcome") != "refused" for q in _questions(w))
        _no_finding_recorded(w)

    asyncio.run(_run(tmp_path, 5, check, saved=older, policy=WAIVE_REFUSALS))


@requires_postgres
def test_a_new_pin_routes_a_refusal_as_it_declares_and_its_policy_answers_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CASE 4 on a pin adopted with this change, with a policy rule for a refusal: the
    reviewing state declares `refused = "decision"`, so the refusal is given as `refused` and
    routed as declared, and the policy's answer is the decision's. The shipped merging state
    sends the head no review approved to a review (`unreviewed`), which approves; the merge gate
    does so before any merge stay is entered for it (sy-refusal-after-findings-waive)."""
    monkeypatch.setenv("SORTYARD_MERGE_GATE_ROUTES", "true")  # the merge gate's routes (R9)
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    assert 'refused = "decision" }' in text and 'unreviewed = "reviewing" }' in text

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        (refused,) = [m for m in _moves(w) if m.get("outcome") == "refused"]
        assert refused["to"] == "decision" and refused.get("cause") != "owner-failed", refused
        (answered,) = [m for m in _moves(w) if m.get("from") == "decision"]
        assert answered["to"] == "checking-after-fix" and "waive" in json.dumps(answered), _moves(w)
        # The merge gate takes the green head no review approved to a review first (R9).
        at = path.index("checking-after-fix")
        # The review after the refusal of that head is the plain retry: its approval is no
        # verdict, and a normal review of the head follows (sy-plain-retry-fresh-review).
        assert path[at:] == [
            "checking-after-fix", "reviewing", "reviewing", "merging", "merged"
        ], path  # fmt: skip
        _no_finding_recorded(w)

    asyncio.run(_run(tmp_path, 1, check, adopted=text, policy=WAIVE_REFUSALS))


def _legacy_refusing(text: str) -> str:
    """The shipped table on the legacy merge path: reviewing still routes `refused` to the
    decision, whose waive leads through checking-after-fix to merging, but merging takes no
    `unreviewed`, so the merge adapter would read the stay's green head as the reviewed one."""
    legacy = text.replace(', unreviewed = "reviewing" }', " }")
    assert 'refused = "decision" }' in legacy and 'unreviewed = "reviewing"' not in legacy
    assert 'waive = "checking-after-fix"' in legacy
    return legacy


def test_a_legacy_merge_table_may_not_declare_refused_at_check() -> None:
    """CASE 6 at check (R9): a table that declares `refused` on a review stay is refused unless
    every merging state binds the merge to the reviewed head (`unreviewed`, rules level 9 on),
    whatever its decision answers. At rules level 9 the same table without `refused` is still
    refused, for its merging state's next not taking `unreviewed`
    (sy-review-failure-route-legacy-merge); the historical level-8 fixture passes as before."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    legacy = _legacy_refusing(text)
    errors, record = definitions.check(definitions.STATE_TABLE, legacy)
    assert record is None
    assert any("next 'refused' is declared only by a table whose merge" in e for e in errors)
    # Without the optional review rules, the reviewing state still runs review Jobs.
    start = legacy.index("[states.reviewing]")
    meta = legacy.index("\nreview = { blocking", start)
    bare = legacy[:meta] + legacy[legacy.index("\n", meta + 1) :]
    errors, record = definitions.check(definitions.STATE_TABLE, bare)
    assert record is None
    assert any("next 'refused' is declared only by a table whose merge" in e for e in errors)
    # A level-8 table is on the legacy merge path whatever its merging state names: its stays
    # are sent no outcomes, so the merge adapter reads the stay's head.
    old = text.replace("\nversion = 9\n", "\nversion = 8\n", 1)
    assert old != text
    errors, _ = definitions.check(definitions.STATE_TABLE, old)
    assert any("next 'refused' is declared only by a table whose merge" in e for e in errors)
    # Without refused, a level-9 table on the legacy merge path is still refused
    # (sy-review-failure-route-legacy-merge): its merging state must take unreviewed, and the
    # diagnostic names it, with no refusal diagnostic.
    older = legacy.replace(', refused = "decision" }', " }")
    errors, record = definitions.check(definitions.STATE_TABLE, older)
    assert record is None
    assert not any("next 'refused' is declared only" in e for e in errors), errors
    assert [e for e in errors if e.startswith("state 'merging': ")] == errors, errors
    assert len(errors) == 1 and "'unreviewed'" in errors[0], errors
    errors, record = definitions.check(definitions.STATE_TABLE, text)
    assert record is not None, errors
    # The historical level-8 fixture is on the legacy merge path and passes as it did; with a
    # refused route added, it gets the refusal diagnostic it got before.
    v8 = (pathlib.Path(__file__).parent / "item_states_v8.toml").read_text()
    errors, record = definitions.check(definitions.STATE_TABLE, v8, definitions.READ)
    assert record is not None, errors
    start = v8.index("[states.reviewing]")
    at = v8.index("\nnext = {", start) + len("\nnext = {")
    routed = v8[:at] + ' refused = "decision",' + v8[at:]
    errors, record = definitions.check(definitions.STATE_TABLE, routed, definitions.READ)
    assert record is None
    assert errors and all(
        "next 'refused' is declared only by a table whose merge" in e for e in errors
    ), errors


@requires_postgres
def test_a_legacy_merge_table_declaring_refused_is_refused_at_adoption_with_a_waiving_policy(
    tmp_path: pathlib.Path,
) -> None:
    """The regression of the class (R9): with a decision policy that answers a refusal `waive`
    itself, a table routing `refused` to the decision on the legacy merge path is refused at
    adoption, and nothing is adopted; the shipped table, which binds the merge, is adopted."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    legacy = _legacy_refusing(text)

    async def run() -> None:
        async with world(tmp_path, adopted=None) as w:
            shipped_policy = policies.shipped_text()
            at = shipped_policy.index("\n[[rules]]") + 1
            body = {
                "text": shipped_policy[:at] + WAIVE_REFUSALS.lstrip() + "\n" + shipped_policy[at:],
                "reason": "a policy that waives a refusal itself",
            }
            reply = w.api.ws("POST", "/definitions/decision-policy/versions", "operator", body)
            assert reply.status == 201, reply.body
            asked = {"text": legacy, "reason": "refused on the legacy merge path"}
            refused = w.api.ws("POST", "/definitions/state-table/versions", "operator", asked)
            assert refused.status == 422, refused.body
            assert "next 'refused' is declared only by a table whose merge" in str(refused.body)
            listed = w.api.ws("GET", "/definitions/state-table/versions", "operator")
            assert legacy not in json.dumps(listed.body)
            asked = {"text": text, "reason": "the shipped table binds the merge"}
            made = w.api.ws("POST", "/definitions/state-table/versions", "operator", asked)
            assert made.status == 201, made.body

    asyncio.run(run())


@requires_postgres
def test_a_saved_legacy_pin_that_declares_refused_takes_a_refusal_as_a_failed_review(
    tmp_path: pathlib.Path,
) -> None:
    """R9, the class closed at the lane: an item pinned to a table saved before the rule (its
    reviewing state routes `refused` to the decision, it is at rules level 9 so its stays are
    sent their outcomes, refused among them, but merging takes no `unreviewed`: the legacy
    merge path) with a decision policy that waives a refusal itself. The lane reads the pinned
    table where it would forward the refusal, and the stay ends owner-failed as before: no
    `refused` outcome, so no waive, no checking-after-fix and no merge of an unapproved head."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    legacy = _legacy_refusing(text)
    assert definitions.check(definitions.STATE_TABLE, legacy)[1] is None  # refused today

    def check(w: World, path: list[str]) -> None:
        with w.connect() as conn:
            row = conn.execute(
                "SELECT table_record FROM sortyard.item_pin WHERE item_id = 'ITEM-1'"
            ).fetchone()
        assert row is not None
        pinned = row[0]
        merging = pinned["states"]["merging"]["next"]
        assert "refused" in pinned["states"]["reviewing"]["next"] and "unreviewed" not in merging
        assert "merging" not in path and "checking-after-fix" not in path, path
        moves = _moves(w)
        assert not [m for m in moves if m.get("outcome") == "refused"], moves
        assert "waive" not in json.dumps([m for m in moves if m.get("from") == "decision"])
        (left,) = [m for m in moves if m.get("from") == "reviewing"][:1]
        assert left["to"] == "decision" and left.get("cause") == "owner-failed", left
        assert all(q.get("outcome") != "refused" for q in _questions(w))
        _no_finding_recorded(w)

    asyncio.run(_run(tmp_path, 5, check, saved=legacy, policy=WAIVE_REFUSALS))


def test_a_refusal_is_routed_only_by_a_table_whose_merge_is_bound_to_the_reviewed_head() -> None:
    """The one rule the lane and adoption both apply (`item.refusal_routed`): the shipped table
    routes a refusal from reviewing; the same table on the legacy merge path (merging takes no
    `unreviewed`), at rules level 8, without `refused`, or for a state that is not reviewing,
    does not."""
    text = (pathlib.Path(__file__).parents[1] / "src/sortyard/kernel/item_states.toml").read_text()
    assert item.refusal_routed(load(text), "reviewing")
    assert not item.refusal_routed(load(text), "fixing")
    assert not item.refusal_routed(load(text), "no-such-state")
    assert not item.refusal_routed(load(_legacy_refusing(text)), "reviewing")
    without = text.replace(', refused = "decision" }', " }").replace("\nrefused = [", "\n# [")
    assert not item.refusal_routed(load(without), "reviewing")
    assert not item.merge_bound(8, [{"unreviewed": "reviewing"}])
    assert not item.merge_bound(True, [{"unreviewed": "reviewing"}])
    assert item.merge_bound(9, [])  # no merge adapter: a person merges
    assert not item.merge_bound(9, [{"unreviewed": "reviewing"}, {"checks-failed": "fixing"}])
    assert item.merge_bound(9, [{"unreviewed": "reviewing"}])


def test_a_refusal_reason_holding_a_nul_is_kept_without_it() -> None:
    """jsonb stores no NUL: a refusal's reason is kept without one, so the stay can end; a
    reason that is nothing but NULs and spaces is no reason, so no refused outcome."""
    from sortyard.lane.worker import outcome_of

    head = "a" * 40
    said = json.dumps({"outcome": "refused", "head": head, "reason": "flag\x00ged"})
    assert outcome_of("reviewing", said, 0.0) == {
        "outcome": "refused",
        "detail": {"head": head, "reason": "flagged"},
    }
    empty = json.dumps({"outcome": "refused", "head": head, "reason": "\x00 "})
    assert outcome_of("reviewing", empty, 0.0) is None
