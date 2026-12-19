"""Rule fix-diff-review (I112/I117: a rule of ours that does not converge is ours to fix).

Seen in the I123 trial on 12-08: sy-adopt-someone-to-ask-2 went round three fix rounds. The
pinned table's merging row sent the fix's own commit back to reviewing (`unreviewed`, trust T2),
whose full verdict sent new findings to another fix round, with nothing counting. Now a review
of a fix's diff only checks that the fix answers the findings sent to it. What it notices is
recorded and the item merges; an earlier finding left unanswered goes to a person. Either way an
item whose reviewer is never done ends in a bounded number of steps, with one fix round.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from sortyard.kernel import policy as policies
from sortyard.kernel.item import MERGE_GATE_ENV, rules_of, send_request
from sortyard.kernel.states import State, StateTable, load, shipped, shipped_text
from sortyard.report import exit_report
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import CHECK, Service, World, drive, spec, world
from tests.test_item_workflow import OPERATOR, Fakes, kernel
from tests.worker_harness import git

ENDED = {"merged", "escalated", "withdrawn"}
EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


def _state(w: World) -> str | None:
    return w.states().get("ITEM-1")


async def _run(
    tmp_path: pathlib.Path,
    review: str,
    check: Callable[[World, list[str]], None],
    adopted: str | None = None,
) -> None:
    actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": review}
    async with world(tmp_path, adopted=adopted, actions=actions) as w:  # shipped: None
        admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
        assert admitted.status == 201, admitted.body
        service = Service(w)
        try:
            await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
        finally:
            await service.kill()
        check(w, w.path("ITEM-1"))


@requires_postgres
def test_a_reviewer_that_is_never_done_gets_one_fix_round_then_the_item_merges(
    tmp_path: pathlib.Path,
) -> None:
    """Each review finds something new. The first review's findings get the one fix round; the
    review of the fix's diff raises nothing the fix was sent, so what it found is recorded and
    the item merges."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        assert path.count("fixing") == 1, path
        assert path.count("reviewing") == 2, path  # the full review, and the fix's diff's
        reviews = [b for b in w.ran if b["mode"] == "review"]
        assert len(reviews) == 2
        # The diff review was told the rule and the findings sent to the fix.
        assert "fix-diff-review" in reviews[1]["text"] and "nit-" in reviews[1]["text"]
        runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
        merged_from = [r for r in runs if r.get("from_state") == "reviewing"][-1]
        assert merged_from["state"] == "merging"

    asyncio.run(_run(tmp_path, "review-nitpick", check))


@requires_postgres
def test_an_earlier_finding_the_fix_leaves_unanswered_is_recorded_and_the_item_merges(
    tmp_path: pathlib.Path,
) -> None:
    """The lead's decision of 12-08 06:16 (I118: the queue works the way the lead works): after
    the one answered fix round the item merges on green CI. The review of the fix's diff
    re-raises the finding it was sent: recorded as unanswered (on the Event, in the exit
    report), and it holds nothing; no person is asked."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        assert path.count("fixing") == 1 and "decision" not in path, path
        (moved,) = [e for e in w.timeline("ITEM-1") if e["facts"].get("fix_diff")]
        assert moved["transition"]["to"] == "merging", moved
        assert moved["facts"]["fix_diff"] == {"earlier": 1, "answered": [], "unanswered": [0]}
        # The exit report shows it on the item.
        with w.connect() as conn:
            found = exit_report.report(conn, WS, "proj-a", EPOCH, datetime.now(UTC))
        (entry,) = found["items"]
        assert entry["fix_diff"] == {"earlier": 1, "answered": [], "unanswered": [0]}
        assert "fix-diff review: 0 of 1 findings sent to the fix answered" in (
            exit_report.render(found)
        )

    asyncio.run(_run(tmp_path, "review-reraise", check))


@requires_postgres
def test_a_security_problem_the_fix_introduced_goes_to_a_person_with_the_record_in_its_stop(
    tmp_path: pathlib.Path,
) -> None:
    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated", path
        assert path.count("fixing") == 1, path
        stop = w.api.ws("GET", "/items/ITEM-1", "viewer").body["stop"]
        assert stop["fired"]["outcome"] == "unanswered-after-fix", stop
        assert stop["fired"]["fix_diff"] == {"earlier": 1, "answered": [0], "unanswered": []}

    asyncio.run(_run(tmp_path, "review-introduce-security", check))


def test_an_item_pinned_to_a_table_without_the_outcome_still_goes_to_a_person() -> None:
    """An item admitted before the rule (its table's reviewing row names no
    unanswered-after-fix, as table 9's) is bounded too: a security problem the fix introduced
    takes the row's unrunnable, which carries the rule, as does an earlier security finding
    re-raised; an earlier finding of another kind re-raised, or anything new of another kind, is
    recorded and approved."""
    from sortyard.lane.worker import fix_diff_bounded

    earlier = [{"key": "keep-me", "text": "t"}, {"key": "done", "text": "t"}]
    found = {"head": "a" * 40, "findings": [{"key": "keep-me", "text": "again"}]}
    kept = fix_diff_bounded({"outcome": "findings", "detail": found}, earlier, None)
    assert kept is not None and kept["outcome"] == "approved"
    assert kept["detail"]["fix_diff"]["answered"] == [1]
    assert kept["detail"]["fix_diff"]["unanswered"] == [0]
    new = {"head": "a" * 40, "findings": [{"key": "nit", "text": "new"}]}
    approved = fix_diff_bounded({"outcome": "findings", "detail": new}, earlier, None)
    assert approved is not None and approved["outcome"] == "approved"
    assert approved["detail"]["noticed"] == [{"key": "nit", "text": "new"}]
    risky = {"head": "a" * 40, "findings": [{"key": "leak", "text": "t", "kind": "security"}]}
    escalated = fix_diff_bounded({"outcome": "findings", "detail": risky}, earlier, ["x"])
    assert escalated is not None and escalated["outcome"] == "unrunnable"
    assert escalated["detail"]["rule"] == "fix-diff-review"
    assert "leak" not in escalated["detail"]["reason"]  # finding keys are withheld from reads
    # An earlier finding of a blocking kind, re-raised, holds for a person (the lead, 12-08
    # 10:00 AM ET): a fixer that answered it "fixed" without fixing it does not merge it.
    old = {"head": "a" * 40, "findings": [{"key": "keep-me", "text": "t", "kind": "security"}]}
    held = fix_diff_bounded({"outcome": "findings", "detail": old}, earlier, None)
    assert held is not None and held["outcome"] == "unrunnable"
    assert held["detail"]["fix_diff"] == {
        "rule": "fix-diff-review", "earlier": 2, "answered": [1], "unanswered": [0],
    }  # fmt: skip
    # An earlier security finding re-raised but moved by the scope to `noticed` holds as well,
    # whether the diff review's verdict was findings or approve.
    grave = [{"key": "keep-me", "text": "t", "kind": "security"}, {"key": "done", "text": "t"}]
    outside = {"head": "a" * 40, "findings": [], "noticed": [{"key": "keep-me", "text": "t"}]}
    for verdict in ("findings", "approved"):
        hidden = fix_diff_bounded({"outcome": verdict, "detail": outside}, grave, None)
        assert hidden is not None and hidden["outcome"] == "unrunnable", verdict
        assert hidden["detail"]["fix_diff"]["unanswered"] == [0], verdict
    # A re-raised finding the scope moved to `noticed` is unanswered all the same.
    moved = {"head": "a" * 40, "findings": [], "noticed": [{"key": "keep-me", "text": "t"}]}
    out = fix_diff_bounded({"outcome": "approved", "detail": moved}, earlier, None)
    assert out is not None and out["detail"]["fix_diff"]["unanswered"] == [0]
    # An approval whose report was cut is held, and what it did not show is unknown.
    short = {"head": "a" * 40, "dropped": 2}
    held = fix_diff_bounded({"outcome": "approved", "detail": short}, earlier, ["x"])
    assert held is not None and held["outcome"] == "unrunnable"
    assert held["detail"]["fix_diff"]["answered"] == []
    assert held["detail"]["fix_diff"]["unknown"] == [0, 1]
    # A report cut to fit may have left out a security problem: unknown, so a person decides.
    cut = {"head": "a" * 40, "findings": [{"key": "nit", "text": "new"}], "dropped": 3}
    unknown = fix_diff_bounded(
        {"outcome": "findings", "detail": cut}, earlier, ["unanswered-after-fix"]
    )
    assert unknown is not None and unknown["outcome"] == "unanswered-after-fix"
    assert "cut" in unknown["detail"]["reason"]


@requires_postgres
def test_an_item_on_the_table_before_the_rule_is_bounded_and_goes_to_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """Items running on the table before the rule (table 9: its reviewing row names no
    unanswered-after-fix) take the row's unrunnable to the decision when the fix introduced a
    security problem, whose default would resume the review: the decision service answers
    escalate for the rule, so a person decides."""

    before = shipped_text().replace(', unanswered-after-fix = "decision"', "")
    before = before.replace(', "unanswered-after-fix"]', "]")
    assert (
        'unanswered-after-fix = "decision"' not in before
        and '"unanswered-after-fix"]' not in before
    )

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated", path
        assert path.count("fixing") == 1, path
        stop = w.api.ws("GET", "/items/ITEM-1", "viewer").body["stop"]
        assert stop["fired"]["outcome"] == "unrunnable", stop
        assert stop["fired"]["decision"] == "escalate", stop

    asyncio.run(_run(tmp_path, "review-introduce-security", check, adopted=before))


@requires_postgres
def test_a_security_finding_the_fix_leaves_unanswered_goes_to_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """The lead's decision of 12-08 10:00 AM ET: any security or data-loss finding still
    unanswered after the one fix round holds for a person, whether the first review raised it
    or the fix introduced it (seen on sortyard#268: a re-raised security finding merged as
    unanswered). The review of the fix's diff re-raises the first review's security finding."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated", path
        assert path.count("fixing") == 1 and "merged" not in path, path
        after = path[path.index("reviewing", path.index("fixing")) :]
        assert after[:2] == ["reviewing", "decision"], path
        stop = w.api.ws("GET", "/items/ITEM-1", "viewer").body["stop"]
        assert stop["fired"]["outcome"] == "unanswered-after-fix", stop
        assert stop["fired"]["fix_diff"] == {"earlier": 1, "answered": [], "unanswered": [0]}

    asyncio.run(_run(tmp_path, "review-reraise-security", check))


@requires_postgres
def test_a_security_finding_re_raised_under_another_kind_still_goes_to_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """The first review's kind counts: a security finding the diff review raises again as
    "other" still holds."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated", path
        stop = w.api.ws("GET", "/items/ITEM-1", "viewer").body["stop"]
        assert stop["fired"]["outcome"] == "unanswered-after-fix", stop

    asyncio.run(_run(tmp_path, "review-reraise-security-as-other", check))


@requires_postgres
def test_a_persons_direct_on_a_held_review_hands_the_fix_the_held_findings_whole_and_the_class(
    tmp_path: pathlib.Path,
) -> None:
    """Seen on 12-08 (the lead, 12:20 PM ET): two items each needed a second person round for a
    security fix that came back narrower. A `direct` on a review the fix-diff rule held handed
    the fix only the person's words: not the reviewer's finding (its key, kind, text and file),
    and the brief asked for that one finding and nothing else. Now the fix gets the held
    findings whole beside the person's direction, answers each by key, and is asked for the
    cause and every instance of it, with a test of the class."""

    def fixes(w: World) -> list[dict[str, Any]]:
        return [b for b in w.ran if b["mode"] == "fix"]

    def reviews(w: World) -> list[dict[str, Any]]:
        return [b for b in w.ran if b["mode"] == "review"]

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit:fix.txt",
            "review": "review-introduce-security",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:  # the shipped table
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) in ENDED, "the held review")
                held = w.path("ITEM-1")
                assert held[-1] == "escalated" and held.count("fixing") == 1, held
                said = "Log no token on any path the fix touches."
                sent = {"answer": "direct", "reason": said}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body
                await drive(w, service, lambda: len(fixes(w)) == 2, "the directed fix")
                await drive(w, service, lambda: len(reviews(w)) == 3, "the directed fix's review")
            finally:
                await service.kill()
            directed = fixes(w)[1]
            # The held finding, whole as the reviewer wrote it, is the fix's to answer by key.
            assert [f["key"] for f in directed["finding"]["findings"]] == ["leak"], directed
            (leak,) = directed["finding"]["findings"]
            assert leak["kind"] == "security" and leak["text"] == "The fix logs a token."
            assert directed["answers"] == [{"key": "leak", "kind": "security"}], directed
            text = directed["text"]
            assert "The fix logs a token." in text and "Answer every finding below" in text
            # The person's words, as a direction, beside the findings.
            assert "A person's direction for this fix" in text and said in text
            # Asked for the cause and its class, not the one instance named.
            assert "fix its cause, not only that instance" in text
            assert "The acceptance test covers the class" in text
            assert "Fix this finding and nothing else" not in text
            # The review of the directed fix checks the findings that fix was handed (the held
            # one), not the first review's.
            third = reviews(w)[2]["text"]
            assert '"key": "leak"' in third and '"key": "keep-me"' not in third, third

    asyncio.run(scenario())


def test_a_re_raised_earlier_security_finding_keeps_its_kind_in_the_hold() -> None:
    """A finding the first review called security, re-raised by the review of the fix under
    kind "other", is held as security: what a person's direct hands the fix, and what its
    answer is judged by."""
    from sortyard.lane.worker import fix_diff_bounded

    earlier = [{"key": "token-in-log", "text": "t", "kind": "security"}]
    again = {"head": "a" * 40, "findings": [{"key": "token-in-log", "text": "u", "kind": "other"}]}
    held = fix_diff_bounded({"outcome": "findings", "detail": again}, earlier, None)
    assert held is not None and held["outcome"] == "unrunnable"
    assert held["detail"]["findings"] == [{"key": "token-in-log", "text": "u", "kind": "security"}]


@requires_postgres
def test_a_persons_continue_on_a_stuck_fix_hands_the_next_fix_its_findings_whole(
    tmp_path: pathlib.Path,
) -> None:
    """Seen on 12-08 (sy-two-party-audit-run-binding-2): a fix answered stuck, a person answered
    continue, and the next fix got only the person's words, not the findings the stuck fix was
    handed. Now a person's answer to a stuck fix goes on with those findings, whole, which the
    next fix answers by key under the class rule."""

    def fixes(w: World) -> list[dict[str, Any]]:
        return [b for b in w.ran if b["mode"] == "fix"]

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "stuck-until-answered:fix.txt",
            "review": "review-introduce-security",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:  # the shipped table
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) in ENDED, "the stuck fix")
                stuck = w.path("ITEM-1")
                assert stuck[-1] == "escalated" and stuck.count("fixing") == 1, stuck
                item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
                assert item["question"]["cause"] == "stuck", item["question"]
                said = "Go on: change the one thing the review asks."
                sent = {"answer": "continue", "reason": said}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body
                await drive(w, service, lambda: len(fixes(w)) == 2, "the continued fix")
            finally:
                await service.kill()
            first, again = fixes(w)
            handed = first["finding"]["findings"]
            assert [f["key"] for f in handed] == ["keep-me"], first["finding"]
            # The continued fix gets the same findings, whole, beside the person's words.
            assert again["finding"]["findings"] == handed, again["finding"]
            assert [a["key"] for a in again["answers"]] == ["keep-me"], again
            text = again["text"]
            assert "Something to change." in text and said in text
            assert "fix its cause, not only that instance" in text
            assert "Fix this finding and nothing else" not in text

    asyncio.run(scenario())


# sy-repeat-finding-redesign (the lead, 2026-12-15): a finding that survives two fix rounds stops
# being patched edge by edge, and a fix that grows the item is flagged to its reviewer.
DESIGNED = {
    "rule": "No token reaches a log line.",
    "place": "src/widget/log.py: redact()",
    "covers": ["every log line the widget writes"],
    "doctrine": [],
    "unchanged": ["the widget's count"],
}
DESIGN_APPROVED = {"design-review": "approved", "checked": ["one rule, one place"]}


def _follow_design(w: World) -> None:
    body = {"follow": "design-stage", "reason": "the design workflow"}
    made = w.api.ws("POST", "/definitions/state-table/versions", "operator", body)
    assert made.status == 201, made.body


@requires_postgres
def test_a_finding_raised_again_after_two_fix_rounds_goes_to_designing_with_its_history(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1: the first review's security finding is re-raised by the review of the first fix's
    diff (held for a person, who directs a second fix), and again by the review of the second
    fix's diff: the item goes to its designer, not a third fix, with the finding history as data
    and the instruction to close the class with the smallest change or narrow the item."""

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit:fix.txt",
            "review": "review-reraise-security",
            "design": "say:" + json.dumps({"design": DESIGNED}),
            "design-review": "say:" + json.dumps(DESIGN_APPROVED),
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            _follow_design(w)
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)

            def designed() -> bool:
                return any(b["mode"] == "design" for b in w.ran) and _state(w) in ENDED

            try:
                await drive(w, service, lambda: _state(w) in ENDED, "the held review")
                held = w.path("ITEM-1")
                assert held[-1] == "escalated" and held.count("fixing") == 1, held
                sent = {"answer": "direct", "reason": "Log no token anywhere."}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body
                await drive(w, service, designed, "the redesign")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path.count("fixing") == 2, path  # never a third fix round
            second = path.index("fixing", path.index("fixing") + 1)
            after = path[second:]
            assert "designing" in after, path
            assert after[after.index("designing") - 1] == "reviewing", path
            (moved,) = [
                e for e in w.timeline("ITEM-1") if e["facts"].get("outcome") == "repeat-finding"
            ]
            assert moved["transition"]["to"] == "designing", moved
            (design,) = [b for b in w.ran if b["mode"] == "design"]
            text = design["text"]
            assert "survived 2 fix rounds" in text
            assert "smallest change that closes the whole class" in text
            assert "narrow the item" in text
            # The history is data, in its own section, never in the spec's fields (R8).
            assert "Findings as data" in text and '"token-in-log"' in text
            assert "token-in-log" not in json.dumps(design["spec"])
            history = text.split("Findings as data", 1)[1]
            assert history.count('"round"') == 2, history

    asyncio.run(scenario())


@requires_postgres
def test_a_fix_that_grows_the_scope_is_reported_to_the_diff_reviewer_who_accepts_it(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2: a fix adding a migration with a new table and a retry, none named in the spec, is
    reported to the review of its diff as scope growth; accepted explicitly, the item merges."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        reviews = [b for b in w.ran if b["mode"] == "review"]
        told = reviews[1]["text"]
        assert "Scope growth" in told and "scope-growth-accepted" in told
        ids = reviews[1]["scope_growth"]
        kinds = {i.split(":", 1)[0] for i in ids}
        assert kinds == {"migration", "new-table", "retry"}, ids
        assert "scope_growth" not in reviews[0]  # the full review is told nothing of it
        # What the review accepted is recorded on the item's run out of that review.
        with w.connect() as conn:
            row = conn.execute(
                "SELECT detail->'scope_growth' FROM sortyard.item_run WHERE item_id = 'ITEM-1'"
                " AND from_state = 'reviewing' AND detail ? 'scope_growth'"
            ).fetchone()
        assert row is not None
        (kept,) = row
        assert sorted(kept["accepted"]) == sorted(ids) == sorted(kept["reported"]), kept

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit-growth:migrations/0002_fix_attempts.sql",
            "review": "review-growth-accept",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
            finally:
                await service.kill()
            check(w, w.path("ITEM-1"))

    asyncio.run(scenario())


@requires_postgres
def test_scope_growth_the_diff_reviewer_does_not_accept_holds_the_item_for_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2: an approval of the fix's diff that does not accept the growth reported to it is
    no acceptance: the item is held for a person, the growth as findings a direct would send."""

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit-growth:migrations/0002_fix_attempts.sql",
            "review": "review-growth-silent",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "escalated" and path.count("fixing") == 1, path
            stop = w.api.ws("GET", "/items/ITEM-1", "viewer").body["stop"]
            assert stop["fired"]["outcome"] == "unanswered-after-fix", stop

    asyncio.run(scenario())


@requires_postgres
def test_a_finding_with_one_fix_round_behaves_as_before_on_the_design_table(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3: on the table that routes repeat findings to the designer, a finding re-raised
    after one fix round is recorded and the item merges, as before; no design Job runs."""

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit:fix.txt",
            "review": "review-reraise",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            _follow_design(w)
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "merged" and path.count("fixing") == 1, path
            assert path.count("designing") == 1, path  # the first, not-risky pass only
            assert not any(b["mode"] == "design" for b in w.ran)

    asyncio.run(scenario())


def test_repeat_finding_counts_the_fix_rounds_a_key_was_sent() -> None:
    """CASE 1 and 3 by the rule alone: two rounds sent the key and the table routes it, a
    redesign; one round, or a table without the route, as before."""
    from sortyard.lane.worker import repeat_finding

    reply = {"outcome": "findings", "detail": {"head": "a" * 40, "findings": [{"key": "k"}]}}
    once = [{"findings": [{"key": "k"}]}]
    twice = [*once, {"findings": [{"key": "k"}, {"key": "j"}]}]
    takes = ["approved", "findings", "repeat-finding"]
    assert repeat_finding(reply, once, takes) is None
    assert repeat_finding(reply, twice, ["approved", "findings"]) is None
    found = repeat_finding(reply, twice, takes)
    assert found is not None and found["outcome"] == "repeat-finding"
    assert found["detail"]["repeated"] == [0] and len(found["detail"]["history"]) == 2
    assert found["detail"]["findings"] == [{"key": "k", "repeated": True}]


@requires_postgres
def test_a_finding_raised_again_after_two_fix_rounds_on_the_shipped_table_goes_to_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1 without opting in: the shipped table has no designer, so the re-raised finding
    goes to a person, whose answers never send it to a third fix."""

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit:fix.txt",
            "review": "review-reraise-security",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) in ENDED, "the held review")
                sent = {"answer": "direct", "reason": "Log no token anywhere."}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body

                def held_again() -> bool:
                    return _state(w) in ENDED and w.path("ITEM-1").count("fixing") == 2

                await drive(w, service, held_again, "the second held review")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path.count("fixing") == 2, path
            stop = w.api.ws("GET", "/items/ITEM-1", "viewer").body["stop"]
            assert stop["fired"]["outcome"] == "repeat-finding", stop
            again = {"answer": "direct", "reason": "One more fix."}
            refused = w.api.ws("POST", "/items/ITEM-1/requests", "operator", again)
            assert refused.status == 422, refused.body

    asyncio.run(scenario())


def test_a_repeat_finding_never_drops_another_blocking_finding_or_a_cut_report() -> None:
    """R9: a new security finding beside the repeated one holds for a person (the rule
    fix-diff-review's hold is kept); a report cut to fit is not redesigned from; every finding
    the review raised reaches the redesign, credential-shaped text masked (R7)."""
    from sortyard.lane.worker import fix_diff_bounded, repeat_finding
    from sortyard.redaction import masked

    takes = ["approved", "findings", "repeat-finding", "unanswered-after-fix"]
    secret = "ghp_" + "a" * 36
    old = {"key": "k", "kind": "security", "text": "leak " + secret}
    rounds = [{"findings": [old]}, {"findings": [old]}]
    new = {"key": "n", "kind": "data-loss", "text": "drops rows"}
    reply = {"outcome": "findings", "detail": {"head": "a" * 40, "findings": [old, new]}}
    bounded = fix_diff_bounded(reply, [old], takes)
    assert bounded is not None and bounded["outcome"] == "unanswered-after-fix"
    assert repeat_finding(reply, rounds, takes, bounded) is None
    cut = {"outcome": "findings", "detail": {"findings": [old], "dropped": 1}}
    assert repeat_finding(cut, rounds, takes, fix_diff_bounded(cut, [old], takes)) is None
    minor = {"key": "m", "kind": "other", "text": "a nit"}
    alone = {"outcome": "findings", "detail": {"findings": [old, minor]}}
    found = repeat_finding(alone, rounds, takes, fix_diff_bounded(alone, [old], takes), masked)
    assert found is not None and found["detail"]["repeated"] == [0]
    assert [f["key"] for f in found["detail"]["findings"]] == ["k", "m"]
    assert secret not in json.dumps(found)
    bare = repeat_finding(alone, rounds, takes, fix_diff_bounded(alone, [old], takes))
    assert bare is not None and "leak" not in json.dumps(bare)  # no mask: no text


def test_growth_the_scan_could_not_list_is_never_accepted() -> None:
    """CASE 2: an `unlisted` entry (growth past the listed ones) holds even when accepted."""
    from sortyard.lane.worker import growth_accepted

    grown = [{"id": "retry:a.py", "kind": "retry"}, {"id": "unlisted:3", "kind": "unlisted"}]
    reply = {"outcome": "approved", "detail": {"head": "a" * 40}}
    held = growth_accepted(reply, grown, ["retry:a.py", "unlisted:3"], ["unanswered-after-fix"])
    assert held is not None and held["outcome"] == "unanswered-after-fix"
    assert held["detail"]["scope_growth"]["unaccepted"] == ["unlisted:3"]


def test_scope_growth_reads_code_not_comments_and_the_spec_by_whole_words(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2: a bounded retry loop and a second Job launched through `launch` are growth; a
    comment saying nothing retries is not; a spec saying `stable` does not name a new table;
    past the limit, the rest is one `unlisted` entry."""
    import subprocess

    from sortyard.services.worker import GROWTH_LIMIT, scope_growth

    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    git("init", "-q")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "0")
    before = git("rev-parse", "HEAD")
    (tmp_path / "a.py").write_text("for attempt in range(3):\n    pass\n")
    (tmp_path / "b.py").write_text("self.launch(call)\n")
    (tmp_path / "c.py").write_text("# this never retries\nx = 1\n")
    (tmp_path / "d.sql").write_text("CREATE TABLE t (id int);\n")
    for n in range(GROWTH_LIMIT + 2):
        (tmp_path / f"r{n}.py").write_text("retry_write()\n")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "1")
    head = git("rev-parse", "HEAD")
    few = scope_growth(tmp_path, before, head, {"outcome": "a stable widget"})
    ids = [e["id"] for e in few]
    assert {"retry:a.py", "agent-invocation:b.py", "new-table:d.sql"} <= set(ids), ids
    assert not any(i.endswith(":c.py") for i in ids), ids
    assert len(few) == GROWTH_LIMIT + 1 and few[-1]["kind"] == "unlisted", ids


# --- scope growth reported in full (sy-repeat-finding-redesign-finding-8b915e8e6b3ada40) --------


@requires_postgres
@pytest.mark.parametrize(
    ("rounds", "reported"),
    [
        ([["fix_write.py"]], 2),
        # The first round also adds a retry to a file named as a suffixed id would be: the second
        # round's retry in scripts/refresh still gets an id of its own, none dropped.
        ([["scripts/refresh", "scripts/refresh#round-2"], ["scripts/refresh"]], 3),
    ],
)
def test_two_fix_rounds_retries_in_one_file_are_both_reported_and_accepting_one_holds(
    tmp_path: pathlib.Path, rounds: list[list[str]], reported: int
) -> None:
    """CASE 1: two fix rounds each add a retry in a different function of the same file; the
    review of the second fix's diff is told of both, and accepting only the first holds the
    item for a person, the second round's retry unaccepted."""

    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit-retry-rounds:" + json.dumps(rounds),
            "review": "review-growth-first-only",
        }
        async with world(tmp_path, adopted=None, actions=actions) as w:
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) in ENDED, "the held review")
                assert w.path("ITEM-1")[-1] == "escalated", w.path("ITEM-1")
                sent = {"answer": "direct", "reason": "Log no token anywhere."}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body

                def held_again() -> bool:
                    return _state(w) in ENDED and w.path("ITEM-1").count("fixing") == 2

                await drive(w, service, held_again, "the second held review")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "escalated" and path.count("fixing") == 2, path
            reviews = [b for b in w.ran if b["mode"] == "review"]
            told = reviews[-1]["scope_growth"]
            assert len(told) == reported and len(set(told)) == reported, told
            assert all(i.startswith("retry:" + rounds[0][0]) for i in told), told
            last = reviews[-1]["text"]
            assert all(i in last for i in told), told
            stop = w.api.ws("GET", "/items/ITEM-1", "viewer").body["stop"]
            assert stop["fired"]["outcome"] == "unanswered-after-fix", stop
            with w.connect() as conn:
                row = conn.execute(
                    "SELECT detail->'scope_growth' FROM sortyard.item_run WHERE item_id = 'ITEM-1'"
                    " AND from_state = 'reviewing' AND detail->'scope_growth' ? 'unaccepted'"
                    " ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
            assert row is not None
            assert row[0]["unaccepted"] == told[1:], row

    asyncio.run(scenario())


async def _told(tmp_path: pathlib.Path, files: dict[str, str], outcome: str) -> list[str]:
    """The scope growth ids the review of a fix's diff is told of, when the item's spec says
    `outcome` and its one fix round adds `files`: built, reviewed, fixed and pushed through the
    worker, the review accepting what it is told so the item merges."""
    actions = {
        "build": "commit:feature.txt",
        "fix": "commit-files:" + json.dumps(files),
        "review": "review-growth-accept",
    }
    async with world(tmp_path, adopted=None, actions=actions) as w:
        assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], spec=spec(outcome)).status == 201
        service = Service(w)
        try:
            await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
        finally:
            await service.kill()
        assert w.path("ITEM-1")[-1] == "merged", w.path("ITEM-1")
        reviews = [b for b in w.ran if b["mode"] == "review"]
        assert len(reviews) == 2 and "fix-diff-review" in reviews[1]["text"]
        return sorted(reviews[1].get("scope_growth") or [])


_TIMEOUT_RETRY = (
    "def fetch(call):\n"
    "    for _ in range(2):\n"
    "        try:\n"
    "            return call()\n"
    "        except TimeoutError:\n"
    "            continue\n"
)


@requires_postgres
def test_what_a_fix_adds_is_read_as_retry_and_agent_growth_by_what_it_does(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2 and 3, as the review of the fix's diff is told: a `for _ in range(2):` loop that
    goes round again on `except TimeoutError: continue` is a retry; a counted loop that only
    appends, and a loop skipping bad input, are not. `subprocess.run(["git", "status"])` is no
    agent invocation; an added `.launch(` is, and so is an agent's program started by a call
    split over lines."""
    files = {
        "retry_timeout.py": _TIMEOUT_RETRY,
        "counted.py": "def two():\n    out = []\n    for _ in range(2):\n        out.append(None)\n"
        "    return out\n",
        "skip_bad.py": "def parse(rows):\n    for row in rows:\n        try:\n"
        "            yield int(row)\n        except ValueError:\n            continue\n",
        "git_status.py": 'import subprocess\nsubprocess.run(["git", "status"])\n',
        "launch.py": "def go(self, call):\n    self.jobs.launch(call)\n",
        "codex_split.py": 'import subprocess\nsubprocess.run(\n    ["codex", "exec", prompt],\n)\n',
    }
    told = asyncio.run(_told(tmp_path, files, "the widget counts to ten"))
    assert told == [
        "agent-invocation:codex_split.py",
        "agent-invocation:launch.py",
        "retry:retry_timeout.py",
    ], told


_TABLES = {
    "schema.sql": "CREATE TABLE widget (id int);\n",
    "migrations/0003_widget_part.sql": "CREATE TABLE widget_part (\n    id int\n);\n",
    "migrations/0004_widget_index.sql": "CREATE INDEX widget_id ON widget (id);\n",
}


@requires_postgres
@pytest.mark.parametrize(
    ("said", "told"),
    [
        (
            "No new tables.",
            [
                "migration:migrations/0003_widget_part.sql",
                "migration:migrations/0004_widget_index.sql",
                "migration:schema.sql",
                "new-table:migrations/0003_widget_part.sql",
                "new-table:schema.sql",
            ],
        ),
        (
            "No new tables or CREATE TABLE statements.",
            [
                "migration:migrations/0003_widget_part.sql",
                "migration:migrations/0004_widget_index.sql",
                "migration:schema.sql",
                "new-table:migrations/0003_widget_part.sql",
                "new-table:schema.sql",
            ],
        ),
        # The table the spec names is the item's, in schema.sql or a migration of its own; an
        # index it does not name is still growth.
        ("It adds a new table for widgets.", ["migration:migrations/0004_widget_index.sql"]),
    ],
)
def test_a_spec_ruling_tables_out_does_not_exempt_a_create_table(
    tmp_path: pathlib.Path, said: str, told: list[str]
) -> None:
    """CASE 4: 'No new tables' (alone or with coordinated phrases) does not exempt an added
    CREATE TABLE; 'adds a new table' does, as new-table and as migration alike."""
    assert asyncio.run(_told(tmp_path, _TABLES, said)) == told


# --- a recheck of a review held as unanswered-after-fix (sy-hiccups-recheck-asks-v2) ------------


def _lead_pushes(w: World, branch: str) -> str:
    """The lead pushes a commit of their own to the item's branch: lead.txt. GitHub's hosting
    side shows it as the pull request's new head; CI then reports on it."""
    clone = w.root / "lead-clone"
    git("clone", "--quiet", w.bare.as_uri(), str(clone), cwd=w.root)
    git("checkout", "--quiet", branch, cwd=clone)
    (clone / "lead.txt").write_text("the lead's answer to the finding\n")
    git("add", "lead.txt", cwd=clone)
    git("commit", "--quiet", "-m", "the lead's fix", cwd=clone)
    git("push", "--quiet", "origin", branch, cwd=clone)
    head = git("rev-parse", "HEAD", cwd=clone)
    w.fake.push(w.repo, branch, sha=head)
    return head


def _recheck(w: World) -> None:
    sent = {"answer": "recheck", "reason": "the lead pushed a fix for the held finding"}
    reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
    assert reply.status == 202, reply.body  # offered for unanswered-after-fix: no 422


async def _held_after_fix(w: World, service: Service) -> None:
    admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
    assert admitted.status == 201, admitted.body
    await drive(w, service, lambda: _state(w) in ENDED, "the held review")
    path = w.path("ITEM-1")
    assert path[-1] == "escalated" and path.count("fixing") == 1, path
    item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
    assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]
    assert "recheck" in item["question"]["answers"], item["question"]


RECHECK_ACTIONS = {
    "build": "commit:feature.txt",
    "fix": "commit:fix.txt",
    "review": "review-reraise-security-until-lead",
}


@requires_postgres
def test_a_recheck_after_the_lead_pushed_a_new_head_reviews_it_whole_before_it_merges(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 7: an item held as unanswered-after-fix takes an operator's recheck; the lead's new
    head goes to the checks, then to a full review of the whole change (not of a fix's diff), on
    that head, and only that review's approval merges it (R9)."""

    def reviews(w: World) -> list[dict[str, Any]]:
        return [b for b in w.ran if b["mode"] == "review"]

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=RECHECK_ACTIONS) as w:
            service = Service(w)
            try:
                await _held_after_fix(w, service)
                held = len(w.path("ITEM-1"))
                lead = _lead_pushes(w, reviews(w)[-1]["branch"])
                _recheck(w)
                await drive(w, service, lambda: _state(w) in {"merged", "withdrawn"}, "merge")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            assert after[-1] == "merged", after
            assert "checking" in after and "reviewing" in after, after
            assert after.index("checking") < after.index("reviewing") < after.index("merging")
            assert "fixing" not in after, after
            third = reviews(w)[2]
            assert len(reviews(w)) == 3
            # A full review of the whole change, on the lead's head exactly.
            assert third["head"] == lead, third
            assert "fix-diff-review" not in third["text"], third["text"]
            assert "recorded" not in third and "since" not in third, third
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            merging = [r for r in runs if r["state"] == "merging"][-1]
            assert merging["from_state"] == "reviewing", merging

    asyncio.run(scenario())


@requires_postgres
def test_a_recheck_with_no_new_head_goes_to_the_no_progress_decision(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CASE 8: the same recheck with no new head since the held review goes to the no-progress
    decision, as a person's again; no review and no fix is run on the held head. Only an item
    started with the merge gate's routes (chart `mergeGate.routes`) takes that route: without
    them it is reviewed whole, as the release before them schedules it
    (tests/test_merge_gate_rollback.py)."""
    monkeypatch.setenv(MERGE_GATE_ENV, "true")

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=RECHECK_ACTIONS) as w:
            service = Service(w)
            try:
                await _held_after_fix(w, service)
                held, ran = len(w.path("ITEM-1")), len(w.ran)
                _recheck(w)

                def asked_again() -> bool:
                    item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
                    after = w.path("ITEM-1")[held:]
                    again = (item.get("question") or {}).get("cause") == "no-progress"
                    return again or "reviewing" in after or "fixing" in after

                await drive(w, service, asked_again, "the no-progress decision")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            checked = after.index("checking")
            assert after[checked + 1 : checked + 3] == ["decision", "escalated"], after
            assert "reviewing" not in after and "fixing" not in after, after
            assert len(w.ran) == ran  # no Job ran on the held head
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert item["question"]["cause"] == "no-progress", item["question"]
            assert item["stop"]["fired"]["cause"] == "no-progress", item["stop"]
            # Why, as the stay recorded it (a read of the runs withholds reasons).
            with w.connect() as conn:
                row = conn.execute(
                    "SELECT r.detail FROM sortyard.item_run AS r JOIN sortyard.item AS i"
                    " ON (i.workspace_id, i.id, i.sequence) = (r.workspace_id, r.item_id,"
                    " r.sequence) WHERE i.workspace_id = %s AND i.id = 'ITEM-1'",
                    (WS,),
                ).fetchone()
            assert row is not None
            asked = row[0]["question"]
            assert asked["state"] == "checking" and "no new head" in asked["detail"]["reason"]

    asyncio.run(scenario())


# --- the recheck's class, through the item workflow on scripted owners ---------------------------
# (round 2: no decision state, a red on the way, a review the table gives no rules, a recheck
# route on a decision other than the one a request is put to)

HELD = "a" * 40
LEAD, REPAIRED = "b" * 40, "c" * 40
_GAP = {"outcome": "gap", "detail": {"need": "secret:X"}}


def _granted() -> dict[str, Any]:
    """A person's recheck of a review held as unanswered-after-fix, as the policy grants it."""
    question = {
        "cause": "request",
        "request": {"id": "r1", "answer": "recheck", "via": policies.CHECKED},
        "detail": {
            "question": {
                "cause": "outcome",
                "outcome": "unanswered-after-fix",
                "detail": {"head": HELD},
            }
        },
    }
    detail = policies.detail(question, "recheck")
    assert detail is not None and detail[policies.RECHECK_HELD] == HELD
    return {"answer": "recheck", "reverse": "withdraw it", "detail": detail}


def _recheck_through(table: StateTable, script: dict[str, list[Any]]) -> Fakes:
    """An item parked on a wait takes the granted recheck and runs on to its end."""
    fakes = Fakes(script={"planning": [_GAP], **script}, decisions=[_granted()])

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            started = await k.start(table=table)
            await k.idle_in(started, "waiting")
            await send_request(
                k.engine, started, request_id="r1", answer="recheck", reason="", by=OPERATOR
            )
            assert (await k.result(started))["state"] == "merged", fakes.states()

    asyncio.run(scenario())
    return fakes


def test_a_recheck_that_goes_red_is_still_reviewed_whole_after_the_checks_are_fixed() -> None:
    """The lead's new head fails a check: the fix of the checks and its way back to the checks
    keep the recheck, so the repaired head's review is a full one (no `since`), on that head."""
    fakes = _recheck_through(
        shipped(),
        {
            "checking": [
                {"outcome": "red", "detail": {"head": LEAD, "finding": "lint"}},
                {"outcome": "green", "detail": {"head": REPAIRED}},
            ],
            "fixing-checks": [{"outcome": "fixed", "detail": {"head": REPAIRED}}],
            "reviewing": [{"outcome": "approved", "detail": {"head": REPAIRED}}],
        },
    )
    assert "fixing-checks" in fakes.states()
    review = fakes.calls_for("reviewing")[-1]["detail"]
    assert review.get(policies.FULL_REVIEW) is True, review
    assert review["head"] == REPAIRED and review["recorded"] is None and "since" not in review


def test_a_recheck_pins_the_checked_head_for_a_review_the_table_gives_no_rules() -> None:
    """A reviewer-owned review the pinned table gives no review rules is pinned to the checked
    head all the same (`recorded`, which the worker pins a review by)."""
    text = shipped_text().replace('review = { blocking = ["security", "data-loss"] }\n', "", 1)
    table = load(text)
    assert "reviewing" not in rules_of(table).review
    fakes = _recheck_through(
        table,
        {
            "checking": [{"outcome": "green", "detail": {"head": LEAD}}],
            "reviewing": [{"outcome": "approved", "detail": {"head": LEAD}}],
        },
    )
    review = fakes.calls_for("reviewing")[-1]["detail"]
    assert review.get(policies.FULL_REVIEW) is True and review["head"] == LEAD, review
    assert "recorded" in review and review["recorded"] is None, review


NO_DECISION = """version = 9

[reasons]
queued = "q"
build-in-progress = "b"
merge-in-progress = "m"
done = "d"
withdrawn = "w"

[states.admitted]
initial = true
queue = true
owner = "scheduler"
limit = "none"
default = "none"
reason = "queued"
next = { dispatched = "building" }

[states.building]
owner = "executor"
limit = "1h"
default = { to = "withdrawn" }
reason = "build-in-progress"
next = { built = "merging" }

[states.merging]
owner = "merge-adapter"
limit = "1h"
default = { to = "withdrawn" }
reason = "merge-in-progress"
next = { merged = "merged" }

[states.merged]
terminal = true
reason = "done"
lifecycle = "merged"

[states.withdrawn]
terminal = true
reason = "withdrawn"
"""


def test_an_item_on_a_table_with_no_decision_state_runs_to_merged() -> None:
    table = load(NO_DECISION)
    fakes = Fakes(script={"admitted": [{"outcome": "dispatched"}]})

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            started = await k.start(table=table)
            assert (await k.result(started))["state"] == "merged", fakes.states()

    asyncio.run(scenario())
    assert fakes.states() == ["admitted", "building", "merging", "merged"]


def test_recheck_is_offered_only_when_the_decision_a_request_is_put_to_routes_it() -> None:
    """A request is put to the decision state whose name sorts first (`request_decision`), in
    whatever order the table has its states: recheck is offered for unanswered-after-fix only
    when that decision routes it, whatever another one routes."""
    table = shipped()
    decision = table.states["decision"]
    no_route = replace(
        decision,
        name="a-decision",
        next={k: v for k, v in decision.next.items() if k != "recheck"},
    )
    later = replace(decision, name="z-decision")

    def with_states(*first: State) -> StateTable:
        rest = {n: s for n, s in table.states.items() if n != "decision"}
        return replace(table, states={**{s.name: s for s in first}, **rest})

    cause = policies.UNANSWERED_AFTER_FIX
    answers = {cause: ["withdraw"]}
    assert "recheck" not in policies.offered(answers, cause, with_states(no_route, later))
    assert "recheck" not in policies.offered(answers, cause, with_states(later, no_route))
    routes, blocked = replace(decision, name="a-decision"), replace(no_route, name="z-decision")
    assert "recheck" in policies.offered(answers, cause, with_states(routes, blocked))
    assert "recheck" in policies.offered(answers, cause, with_states(blocked, routes))
    assert "recheck" in policies.offered(answers, cause, table)


# sy-no-change-green-to-review (rove-1755): a fix of a red check answered no-change after the
# head's required checks went green (a re-run passed), and each continue only sent the fix again.


_LOG = (
    b"===================== short test summary info =====================\n"
    b"FAILED tests/test_widget.py::test_counts_to_ten - AssertionError: 9 != 10\n"
    b"=============== 1 failed, 12 passed in 1.00s ===============\n"
)


async def _red_head(w: World, service: Service) -> str:
    """The build's head fails its required check, with a log a fix can read."""
    from tests.runtime_harness import CHECK

    await drive(w, service, lambda: _state(w) == "checking" and bool(w.repo.pulls), "checking")
    (pull,) = [p for p in w.repo.pulls if p.open]
    said = {"title": "1 failed", "summary": "test_counts_to_ten"}
    w.fake.check(w.repo, pull.head, CHECK, "failure", output=said, log=_LOG)
    w.ci_held = False
    return pull.head


def _rerun_green(w: World) -> None:
    """The head's required check is run again and passes (as a re-run on GitHub would)."""
    from tests.runtime_harness import CHECK

    (pull,) = [p for p in w.repo.pulls if p.open]
    w.fake.check(w.repo, pull.head, CHECK, "success", again=True)


def _reviewed_heads(w: World) -> list[str]:
    return [str(b.get("head") or b.get("sha") or "") for b in w.ran if b["mode"] == "review"]


@requires_postgres
def test_a_no_change_on_a_head_gone_green_goes_to_reviewing_without_a_decision(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1. The head is red, the fix is sent; before it ends the head's required check is
    re-run and passes, and the fixer answers no-change. The CI adapter reads the head's checks:
    green, so the item goes to reviewing with that head, and no decision is made."""

    async def scenario() -> None:
        # The fake reviewer approves a change that adds fix.txt.
        actions = {"build": "commit:fix.txt", "fix": "say:nothing to change", "review": "review"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            w.ci_held, w.held = True, {"ITEM-1:fix"}
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await _red_head(w, service)
                await drive(w, service, lambda: _state(w) == "fixing-checks", "fix sent")
                (pull,) = [p for p in w.repo.pulls if p.open]
                head = pull.head
                _rerun_green(w)
                w.held = set()
                await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "merged", path
            assert "decision" not in path and "escalated" not in path, path
            at = path.index("fixing-checks")
            assert path[at + 1] == "reviewing", path
            (moved,) = [
                e
                for e in w.timeline("ITEM-1")[5:]
                if e["transition"]["from"] == "fixing-checks"
                and e["transition"]["to"] == "reviewing"
            ]
            assert moved["facts"]["outcome"] == "checks-green", moved["facts"]
            # The review read the very head the fix left as it was: nothing was pushed.
            assert remote_head_of(w) == head
            assert not [b for b in w.ran if b["mode"] == "fix" and b.get("pushed")]

    asyncio.run(scenario())


def remote_head_of(w: World) -> str | None:
    from tests.worker_harness import remote_head

    return remote_head(w.bare, w.branch("ITEM-1"))


@requires_postgres
def test_a_no_change_on_a_red_head_goes_to_the_decision_and_its_recheck_reviews_once_green(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2. The head is still red when the fixer answers no-change: the decision, as today
    (no-change is not the table's to answer: a person is asked). CASE 3. That decision offers
    recheck; the head's check is re-run and passes, the operator answers recheck, the head's
    checks are read again and the item goes to reviewing, then merges."""

    async def scenario() -> None:
        # The fake reviewer approves a change that adds fix.txt.
        actions = {"build": "commit:fix.txt", "fix": "say:nothing to change", "review": "review"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            w.ci_held = True
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await _red_head(w, service)
                await drive(w, service, lambda: _state(w) == "escalated", "a person is asked")
                path = w.path("ITEM-1")
                at = path.index("fixing-checks")
                assert path[at + 1] == "decision" and "reviewing" not in path, path
                item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
                assert item["stop"]["fired"]["outcome"] == "no-change", item["stop"]
                assert item["question"]["cause"] == "no-change", item["question"]
                assert "recheck" in item["question"]["answers"], item["question"]  # offered
                # Not green yet: a recheck now would only read red again. The check is re-run.
                _rerun_green(w)
                body = {"answer": "recheck", "reason": "the check passed on a re-run"}
                sent = w.api.ws("POST", "/items/ITEM-1/requests", "operator", body)
                assert sent.status == 202, sent.body
                await drive(w, service, lambda: _state(w) != "escalated", "the recheck taken")
                await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "merged", path
            after = path[path.index("escalated") + 1 :]
            assert "fixing-checks" not in after, path
            assert after.index("checking") < after.index("reviewing"), path

    asyncio.run(scenario())


@requires_postgres
def test_a_no_change_of_a_fix_sent_for_a_merge_conflict_goes_to_the_decision_though_green(
    tmp_path: pathlib.Path,
) -> None:
    """green-merge-conflict-fix-loop: a merge conflict sends the item to fixing with its checks
    green throughout. The fixer's no-change is not a red check's: it goes to the decision, not
    checks-green, and no further fixer is launched."""

    async def scenario() -> None:
        actions = {"build": "commit:fix.txt", "fix": "say:nothing to change", "review": "review"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            w.held = {"ITEM-1:review"}
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) == "reviewing", "reviewing")
                (pull,) = [p for p in w.repo.pulls if p.open]
                pull.conflict = True  # the base moved under it; its checks stay green
                w.held = set()
                await drive(w, service, lambda: _state(w) in ENDED, "a person is asked")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "escalated", path
            at = path.index("fixing")
            assert path[at - 1] == "merging" and path[at + 1] == "decision", path
            outcomes = [e["facts"].get("outcome") for e in w.timeline("ITEM-1")]
            assert "checks-green" not in outcomes, outcomes
            assert len([b for b in w.ran if b["mode"] == "fix"]) == 1

    asyncio.run(scenario())


@requires_postgres
def test_an_approved_head_gone_red_while_merging_and_green_again_is_reviewed_with_its_record(
    tmp_path: pathlib.Path,
) -> None:
    """fixing-checks-green-skips-review, checks-green-missing-merge-evidence: the head was
    approved, then a required check failed while merging (fixing, after the review). The check
    is re-run and passes and the fixer answers no-change: the item goes to reviewing with that
    head (not through the checks after the fix to the merge), and the outcome carries the green
    record a person-owned merge is matched against (pull request, head, passed checks), which
    the item's last green check reads."""
    from sortyard.kernel.store import Items
    from tests.runtime_harness import CHECK

    async def scenario() -> None:
        actions = {"build": "commit:fix.txt", "fix": "say:nothing to change", "review": "review"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            w.held = {"ITEM-1:review", "ITEM-1:fix"}
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) == "reviewing", "reviewing")
                (pull,) = [p for p in w.repo.pulls if p.open]
                head = pull.head
                said = {"title": "1 failed", "summary": "test_counts_to_ten"}
                w.fake.check(
                    w.repo, head, CHECK, "failure", output=said, log=_LOG, again=True
                )  # a required check fails on the approved head before it merges
                w.held = {"ITEM-1:fix"}
                await drive(w, service, lambda: _state(w) == "fixing", "fix sent")
                _rerun_green(w)
                w.held = set()
                await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "merged", path
            assert "decision" not in path and "escalated" not in path, path
            at = path.index("fixing")
            assert path[at - 1] == "merging" and path[at + 1] == "reviewing", path
            assert "checking-after-fix" not in path, path
            (moved,) = [
                e
                for e in w.timeline("ITEM-1")
                if e["transition"]["from"] == "fixing" and e["transition"]["to"] == "reviewing"
            ]
            assert moved["facts"]["outcome"] == "checks-green", moved["facts"]
            green = Items(w.connect).last_green_check(WS, "ITEM-1")
            assert green is not None, green
            assert green["head"] == head and green["pull"] == pull.number, green
            assert CHECK in green["checks"], green

    asyncio.run(scenario())


# --- the decision a request is put to, on a table restored from its jsonb record ----------------
# (sy-hiccups-recheck-asks-v2, review finding 3: the API read the pinned table from its jsonb
# `table_record`, whose states come back in jsonb key order, not the TOML order the workflow
# puts a request to the first decision by)

REQUEST_DECISION = "a-request-decision"
#: How the request decision's question lists its answers in a test table: as shipped (recheck not
#: listed for unanswered-after-fix), with recheck listed for it, or with no answers maps at all.
ANSWERS = ("shipped", "listed", "none")
#: How the item's pin names the request decision: named (`to_record` now), or not at all (a pin
#: made before the name was kept, read back from jsonb in its key order).
PINS = ("named", "before")


def _two_decisions(*, request_rechecks: bool, answers: str = "shipped") -> str:
    """The shipped table with a second decision state, `a-request-decision`, before `decision`
    in TOML order: requests are put to it. Exactly one of the two routes recheck to the checks:
    the request decision when `request_rechecks`, else `decision`; the other sends it to a wait
    (no checks, no review after them). A wait's limit leads to the request decision, so it is
    reached. jsonb orders keys shorter first: `decision` comes back first. `answers`: see
    ANSWERS."""
    text = shipped_text()
    at = text.index("[states.decision]\n")
    end = text.index("\n[states.decision.answers]")
    route = 'recheck = "checking", '
    block = text[at:end].replace("[states.decision]", f"[states.{REQUEST_DECISION}]", 1)
    decision = text[at:end]
    elsewhere = 'recheck = "waiting", '
    if request_rechecks:
        decision = decision.replace(route, elsewhere, 1)
    else:
        block = block.replace(route, elsewhere, 1)
    assert elsewhere in (decision if request_rechecks else block)
    text = text[:at] + block + "\n" + decision + text[end:]
    if answers == "listed":
        listed = 'unanswered-after-fix = ["direct", '
        assert text.count(listed) == 1
        text = text.replace(listed, 'unanswered-after-fix = ["recheck", "direct", ')
    elif answers == "none":
        at = text.index("\n[states.decision.answers]\n")
        end = text.index("\n[states.escalated]", at)
        text = text[:at] + text[end:]
        assert ".answers]" not in text
    waits = 'default = { to = "decision" }\nreason = "waiting-on-need"'
    assert waits in text
    return text.replace(waits, waits.replace('"decision"', f'"{REQUEST_DECISION}"'), 1)


def _as_jsonb(value: Any) -> Any:
    """`value` as Postgres jsonb gives it back: an object's keys shorter first, then bytewise."""
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: (len(k.encode()), k.encode()))
        return {k: _as_jsonb(value[k]) for k in keys}
    if isinstance(value, list):
        return [_as_jsonb(v) for v in value]
    return value


def _pin_made_before(w: World, pin: str) -> None:
    """With `pin` "before", the item's pin as one made before the request decision was named:
    its jsonb table_record without the name (the running workflow keeps its own input)."""
    if pin == "before":
        with w.connect() as conn:  # a pin is written once: its guard is set aside to age it
            conn.execute("SET LOCAL session_replication_role = replica")
            conn.execute(
                "UPDATE sortyard.item_pin SET table_record = table_record - 'request_decision'"
                " WHERE item_id = 'ITEM-1'"
            )


def _asked(w: World) -> dict[str, Any]:
    item: dict[str, Any] = w.api.ws("GET", "/items/ITEM-1", "viewer").body
    assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]
    return item


@requires_postgres
@pytest.mark.parametrize("pin", PINS)
@pytest.mark.parametrize("answers", ANSWERS)
def test_recheck_is_not_offered_when_the_request_decision_does_not_route_it(
    tmp_path: pathlib.Path, answers: str, pin: str
) -> None:
    """CASE 1: `decision` routes recheck and `a-request-decision` (first in TOML order, the one
    a request is put to) does not: getItem does not offer recheck and requestItemChange with
    recheck is refused. So too when the table lists recheck for the question, when it lists no
    answers at all, and when the item's pin was made before the request decision was named."""

    async def scenario() -> None:
        table = _two_decisions(request_rechecks=False, answers=answers)
        async with world(tmp_path, adopted=table, actions=RECHECK_ACTIONS) as w:
            service = Service(w)
            try:
                admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
                assert admitted.status == 201, admitted.body
                await drive(w, service, lambda: _state(w) in ENDED, "the held review")
            finally:
                await service.kill()
            _pin_made_before(w, pin)
            question = _asked(w)["question"]
            assert question is None or "recheck" not in question["answers"], question
            sent = {"answer": "recheck", "reason": "the lead pushed a fix for the held finding"}
            reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
            assert reply.status == 422, reply.body

    asyncio.run(scenario())


@requires_postgres
@pytest.mark.parametrize("pin", PINS)
@pytest.mark.parametrize("answers", ANSWERS)
def test_recheck_is_offered_and_run_when_the_request_decision_routes_it(
    tmp_path: pathlib.Path, answers: str, pin: str
) -> None:
    """CASE 2: the same table with the routes swapped: recheck is offered, accepted, and the
    workflow runs the checks on the lead's new head; whatever the table lists for the question,
    and whether or not the item's pin names the request decision."""

    async def scenario() -> None:
        table = _two_decisions(request_rechecks=True, answers=answers)
        async with world(tmp_path, adopted=table, actions=RECHECK_ACTIONS) as w:
            service = Service(w)
            try:
                admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
                assert admitted.status == 201, admitted.body
                await drive(w, service, lambda: _state(w) in ENDED, "the held review")
                _pin_made_before(w, pin)
                question = _asked(w)["question"]
                assert question is not None and "recheck" in question["answers"], question
                held = len(w.path("ITEM-1"))
                branch = [b for b in w.ran if b["mode"] == "review"][-1]["branch"]
                _lead_pushes(w, branch)
                _recheck(w)  # accepted: 202
                await drive(w, service, lambda: _state(w) in {"merged", "withdrawn"}, "merge")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            assert after[-1] == "merged", after
            assert REQUEST_DECISION in after, after
            assert after.index(REQUEST_DECISION) < after.index("checking"), after

    asyncio.run(scenario())


def test_a_table_restored_from_its_record_puts_requests_to_the_same_decision() -> None:
    """CASE 3: a table restored through states.from_record, from its record as jsonb orders it,
    picks the same request decision as the table it was made from, so the API offers recheck
    exactly when the workflow's request decision routes it: also from a record made before the
    name was kept, read in TOML order (a workflow's input) or jsonb order (a pin, a definition),
    and the record made again from such a table names the same one."""
    from sortyard.kernel.states import decision_answers, from_record, request_decision, to_record

    cause = policies.UNANSWERED_AFTER_FIX
    for answers in ANSWERS:
        for text, offered in (
            (shipped_text(), True),
            (_two_decisions(request_rechecks=False, answers=answers), False),
            (_two_decisions(request_rechecks=True, answers=answers), True),
        ):
            table = load(text)
            record = json.loads(json.dumps(to_record(table)))
            before = {k: v for k, v in record.items() if k != "request_decision"}
            picked = request_decision(table)
            assert picked is not None
            for kept in (record, _as_jsonb(record), before, _as_jsonb(before)):
                restored = from_record(kept)
                assert request_decision(restored) is not None
                assert request_decision(restored).name == picked.name, kept.keys()  # type: ignore[union-attr]
                assert to_record(restored).get("request_decision") == picked.name
                assert policies.rechecks(restored) is offered
                listed = decision_answers(restored)
                assert ("recheck" in policies.offered(listed, cause, restored)) is offered
            assert policies.rechecks(table) is offered
    # The case table's request decision is the one first in TOML order, and jsonb puts the other
    # first: the rule, not the order, says which.
    table = load(_two_decisions(request_rechecks=False))
    assert request_decision(table).name == REQUEST_DECISION  # type: ignore[union-attr]
    restored = from_record(_as_jsonb(to_record(table)))
    assert next(n for n, s in restored.states.items() if s.decision) == "decision"


# --- the scope-growth scan reads only what the branch changes (sy-scope-scan-branch-changes-only)

_RETRY = "def write():\n    for attempt in range(3):\n        pass\n"


def _main_gains(w: World, files: dict[str, str]) -> None:
    """main moves on after the item's build: a commit adding `files` lands on it (another
    item's merge, as #432 brought tests/test_notify_webpush.py)."""
    clone = w.root / "main-clone"
    git("clone", "--quiet", w.bare.as_uri(), str(clone), cwd=w.root)
    git("checkout", "--quiet", "main", cwd=clone)
    for name, text in files.items():
        (clone / name).parent.mkdir(parents=True, exist_ok=True)
        (clone / name).write_text(text)
        git("add", name, cwd=clone)
    git("commit", "--quiet", "-m", "another item's merge", cwd=clone)
    git("push", "--quiet", "origin", "main", cwd=clone)


@requires_postgres
@pytest.mark.parametrize(
    ("on_main", "fix", "told"),
    [
        # CASE 1: the fix merges main, which brought tests/x.py with a retry in it; the branch
        # does not otherwise change it: no entry for it.
        ({"tests/x.py": _RETRY}, "merge-main-files:" + json.dumps({"fix.txt": "fixed\n"}), []),
        # CASE 2: the branch itself adds tests/x.py with a retry: reported as today.
        ({}, "commit-files:" + json.dumps({"tests/x.py": _RETRY}), ["retry:tests/x.py"]),
        # CASE 3: main brought tests/x.py; the branch merges it and adds a retry to it: reported.
        (
            {"tests/x.py": "x = 1\n"},
            "merge-main-files:" + json.dumps({"tests/x.py": "x = 1\n" + _RETRY}),
            ["retry:tests/x.py"],
        ),
        # CASE 1, main moving during the fix: another item's merge lands tests/x.py on main
        # after the worker cloned; the fix fetches and merges it: still no entry for it.
        (
            {},
            "main-moves-merge-files:{remote}|"
            + json.dumps({"tests/x.py": _RETRY})
            + "|"
            + json.dumps({"fix.txt": "fixed\n"}),
            [],
        ),
        # CASE 2 for paths Git writes otherwise in a diff's header: a spaced one (a tab after
        # it), one with a byte beyond UTF-8 and one with a quote (C-quoted): reported as today.
        (
            {},
            "commit-files:"
            + json.dumps(
                {"tests/my test.py": _RETRY, "tests/x\udcff.py": _RETRY, 'tests/"q".py': _RETRY}
            ),
            ['retry:tests/"q".py', "retry:tests/my test.py", "retry:tests/x\ufffd.py"],
        ),
    ],
)
def test_the_fix_rounds_scope_scan_reports_only_what_the_branch_changes(
    tmp_path: pathlib.Path, on_main: dict[str, str], fix: str, told: list[str]
) -> None:
    """The review of a fix's diff is told of scope growth only in paths the branch changes
    relative to its merge base with main; a match in a file merging main brought in is none,
    even when main moved after the worker cloned it."""
    fix = fix.replace("{remote}", (tmp_path / "walwarden/app.git").as_uri())

    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": fix, "review": "review-growth-accept"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            spec_ = spec("a stable widget")
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], spec=spec_).status == 201
            service = Service(w)
            try:
                built = lambda: any(b["mode"] == "build" for b in w.ran)  # noqa: E731
                await drive(w, service, built, "ITEM-1 built")
                if on_main:
                    _main_gains(w, on_main)
                await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
            finally:
                await service.kill()
            assert w.path("ITEM-1")[-1] == "merged", w.path("ITEM-1")
            fixes = [b for b in w.ran if b["mode"] == "fix"]
            assert len(fixes) == 1, fixes
            reviews = [b for b in w.ran if b["mode"] == "review"]
            assert len(reviews) == 2 and "fix-diff-review" in reviews[1]["text"]
            assert sorted(reviews[1].get("scope_growth") or []) == told

    asyncio.run(scenario())


# --- sy-scope-waive-carries-to-merge: a person's waive at a scope-growth stop ---
# (lead, 2026-12-17: sy-notify-email-v2 looped five times on a waived `unlisted` entry)

GROWTH_ACTIONS = {
    "build": "commit:feature.txt",
    "fix": "commit-growth-unlisted-then-retry",
    "review": "review-growth-accept",
}


async def _held_on_growth(w: World, service: Service) -> list[str]:
    """The item's approved review of its fix's diff leaves the scan's `unlisted` entry (no
    review accepts it): it stops for a person on the scope growth. Its growth ids, as told."""
    assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature").status == 201
    await drive(w, service, lambda: _stopped(w), "the scope-growth stop")
    path = w.path("ITEM-1")
    assert path[-1] == "escalated" and path.count("fixing") == 1, path
    item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
    assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]
    reviews = [b for b in w.ran if b["mode"] == "review"]
    told = list(reviews[-1]["scope_growth"])
    assert any(i.startswith("unlisted") for i in told), told
    return told


def _stopped(w: World) -> bool:
    """The item ended, and an escalated end's `escalation` Event is in its timeline too. That
    Event is appended by its own step after the stay's record (`Ledger.escalate`), so a count
    of the path taken before it lands is one short, and the Event landing later reads as a new
    stay of the same `escalated` state."""
    if _state(w) not in ENDED:
        return False
    last = w.timeline("ITEM-1")[-1]["transition"]
    return _state(w) != "escalated" or last["name"] == "escalation"


def _ended_after(w: World, held: int) -> Callable[[], bool]:
    """The item ended again, past the `held` entries its path had at the (settled) stop, and
    only once the person's answer was taken: a decision entered since."""
    return lambda: "decision" in w.path("ITEM-1")[held:] and _stopped(w)


def _answer(w: World, answer: str, role: str = "operator") -> None:
    sent = {"answer": answer, "reason": "the scope growth is the item's, accepted as is"}
    reply = w.api.ws("POST", "/items/ITEM-1/requests", role, sent)
    assert reply.status in (200, 201, 202), reply.body


@requires_postgres
def test_a_persons_waive_of_a_scope_growth_stop_merges_on_green_checks(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1: a person's waive at the scope-growth stop accepts the growth reported up to it
    and the reviewed head: the item goes through its checks to merged, with no further review
    and no second stop for the same entries."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=GROWTH_ACTIONS) as w:
            service = Service(w)
            try:
                await _held_on_growth(w, service)
                held = len(w.path("ITEM-1"))
                _answer(w, "waive")
                await drive(w, service, _ended_after(w, held), "merged")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            assert after[-1] == "merged", after
            assert "reviewing" not in after and "fixing" not in after, after
            assert after[0] == "decision", after  # the waive's own pass
            assert "decision" not in after[1:] and "escalated" not in after, after
            assert len([b for b in w.ran if b["mode"] == "review"]) == 2

    asyncio.run(scenario())


def _red_waived_head(w: World) -> str:
    """The waived head fails its checks this time (a flaky run, say): a fix of them. The head."""
    (pull,) = [p for p in w.repo.pulls if p.open]
    failed = {"title": "1 failed", "summary": "test_widget failed"}
    log = b"FAILED tests/test_widget.py::test_counts\n"
    w.fake.check(w.repo, pull.head, CHECK, "failure", output=failed, log=log)
    w.red_once.add("ITEM-1")
    return str(pull.head)


def _told_after_waive(review: dict[str, Any], head: str) -> None:
    """The review of the fix after the waive reviews the diff since the waived head, and is
    handed none of the waived hold's entries as findings the fix was to answer."""
    assert f"git diff {head}" in review["text"] or head in review["text"], review["text"][:3000]
    assert '"scope-growth:' not in review["text"], review["text"][:3000]


@requires_postgres
@pytest.mark.parametrize("role", ["operator", "admin"])
def test_a_fix_round_after_a_scope_waive_is_told_only_its_own_growth(
    tmp_path: pathlib.Path, role: str
) -> None:
    """CASE 2: after the waive (an operator's or an admin's), the head fails its checks; the
    fix of them adds new growth, which is reported to the review of its diff (and only it: the
    waived entries are accepted) and judged as today: accepted, the item merges."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=GROWTH_ACTIONS) as w:
            service = Service(w)
            try:
                waived = await _held_on_growth(w, service)
                held = len(w.path("ITEM-1"))
                head = _red_waived_head(w)
                _answer(w, "waive", role)
                await drive(w, service, _ended_after(w, held), "merged")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert after[-1] == "merged", json.dumps(item.get("stop"))[:1500]
            assert after.count("fixing") == 1 and "reviewing" in after, after
            reviews = [b for b in w.ran if b["mode"] == "review"]
            assert len(reviews) == 3, len(reviews)
            told = reviews[-1]["scope_growth"]
            assert [i.split(":", 1)[0] for i in told] == ["retry"], told
            assert not set(told) & set(waived), (told, waived)
            _told_after_waive(reviews[-1], head)

    asyncio.run(scenario())


@requires_postgres
def test_growth_after_a_scope_waive_left_unaccepted_stops_the_item_for_it_alone(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2: the waive accepts only the growth reported up to it. The fix after it adds a
    retry the review of its diff leaves unaccepted: the item stops again, for that retry
    alone, never for the waived entries."""

    async def scenario() -> None:
        actions = {**GROWTH_ACTIONS, "review": "review-growth-accept-but-retry"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            service = Service(w)
            try:
                waived = await _held_on_growth(w, service)
                held = len(w.path("ITEM-1"))
                head = _red_waived_head(w)
                _answer(w, "waive")
                await drive(w, service, _ended_after(w, held), "the retry's stop")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            assert after[-1] == "escalated" and after.count("fixing") == 1, after
            assert "merged" not in after, after
            reviews = [b for b in w.ran if b["mode"] == "review"]
            assert len(reviews) == 3, len(reviews)
            told = reviews[-1]["scope_growth"]
            assert [i.split(":", 1)[0] for i in told] == ["retry"], (told, waived)
            _told_after_waive(reviews[-1], head)
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]
            # The stop names the retry's entry, and none of the waived ones.
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            holds = [r for r in runs if r["state"] == "decision" and r["from_state"] == "reviewing"]
            assert len(holds) == 2, holds
            last = holds[-1]["detail"]
            assert last["rule"] == "scope-growth" and last["scope_growth"]["unaccepted"] == told, (
                last
            )

    asyncio.run(scenario())


def test_only_waive_and_accept_out_of_scope_accept_a_scope_growth_stops_growth() -> None:
    """A defer at a scope-growth stop is as before, on a pinned table that offers it there (the
    shipped one does not): it closes none of the stop's entries, so it admits no follow-up item
    and names no held review, and the workflow takes no acceptance from it. A waive or an
    accept-out-of-scope, from an operator or an admin, accepts the growth and the head."""
    from sortyard.api.handlers import _held_rule
    from sortyard.kernel.item import _scope_growth_waived

    head = "a" * 40
    question = {"detail": {"rule": "scope-growth", "head": head}}
    assert _held_rule(question, "defer") is None
    for answer in ("waive", "accept-out-of-scope"):
        assert _held_rule(question, answer) == "scope-growth"
    fix_diff = {"detail": {"rule": policies.FIX_DIFF_RULE}}
    assert _held_rule(fix_diff, "defer") == policies.FIX_DIFF_RULE  # unchanged
    for role in ("operator", "admin"):
        for answer in ("waive", "accept-out-of-scope", "defer"):
            request = {"via": policies.CHECKED, "by": {"role": role}}
            asked = {"request": request, "detail": question["detail"]}
            detail = {"closed": {"answer": answer, "held": 7}, "head": head}
            taken = _scope_growth_waived(asked, detail, answer, "policy")
            assert taken is (answer != "defer"), (role, answer)


@requires_postgres
def test_a_direct_at_a_scope_growth_stop_sends_a_fix_and_the_entries_still_need_acceptance(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3: a direct (not a waive) sends a fix as today; the review of its diff is told the
    earlier entries too, which still need acceptance: the `unlisted` one, never accepted,
    stops the item again."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=GROWTH_ACTIONS) as w:
            service = Service(w)
            try:
                first = await _held_on_growth(w, service)
                held = len(w.path("ITEM-1"))
                _answer(w, "direct")
                await drive(w, service, _ended_after(w, held), "the second stop")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            assert after[-1] == "escalated" and after.count("fixing") == 1, after
            reviews = [b for b in w.ran if b["mode"] == "review"]
            assert len(reviews) == 3, len(reviews)
            told = reviews[-1]["scope_growth"]
            assert set(first) <= set(told), (first, told)
            assert any(i.startswith("retry") for i in told), told
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]

    asyncio.run(scenario())


@requires_postgres
def test_a_security_finding_a_fix_after_a_scope_waive_introduces_stops_for_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """R9 after the waive: the head fails its checks and the fix of them introduces a security
    problem. The review of its diff is bounded by the fix-diff rule as any fix's: the item stops
    for a person (`unanswered-after-fix`), never sent to another automatic fix."""

    async def scenario() -> None:
        actions = {**GROWTH_ACTIONS, "review": "review-growth-accept-then-security"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            service = Service(w)
            try:
                await _held_on_growth(w, service)
                held = len(w.path("ITEM-1"))
                _red_waived_head(w)
                _answer(w, "waive")
                await drive(w, service, _ended_after(w, held), "the security stop")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            assert after[-1] == "escalated" and after.count("fixing") == 1, after
            assert "merged" not in after, after
            assert len([b for b in w.ran if b["mode"] == "review"]) == 3
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]

    asyncio.run(scenario())


def test_a_review_after_a_scope_waive_is_bounded_before_its_growth_is_judged() -> None:
    """R9 after the waive, as the launcher observes the review of the next fix's diff (no
    earlier findings, since the waive closed the hold): a security finding the fix introduced,
    or a legacy report cut to fit whose visible findings are all outside the item's scope, is
    put to a person; neither starts another fix nor is approved."""
    from sortyard.lane.worker import job_name
    from tests.test_lane_worker import HEAD as REVIEWED
    from tests.test_lane_worker import TENANT, call, result
    from tests.test_lane_worker import world as lane_world

    takes = ["approved", "findings", "unanswered-after-fix"]
    leak = [{"key": "leak", "text": "The fix logs a token.", "kind": "security"}]
    outside = [{"key": "infra-tag", "text": "Not pinned.", "repository": "walwarden/infra",
                "file": "deploy.tf"}]  # fmt: skip
    reports = {
        "ITEM-1": result("findings", finding="leak", findings=leak),
        "ITEM-2": result("findings", finding="infra-tag", findings=outside, dropped=2),
    }
    with lane_world() as w:
        launcher = w.launcher()
        launcher._reviewed_commit = lambda tenant, item: "c" * 40
        launcher._last_findings = lambda tenant, item: []
        launcher._scope_accepted = lambda tenant, item: True
        launcher._scope_growth = lambda tenant, item: []
        for n, (item, report) in enumerate(reports.items(), 1):
            stay = call(item, "reviewing", n, detail={"head": REVIEWED, "outcomes": takes})
            launcher.launch(stay)
            w.cluster.finish(job_name(TENANT, item, n), report)
            said = launcher.observe(stay)
            assert said is not None and said["outcome"] == "unanswered-after-fix", (item, said)


# --- the growth cutoff is the recorded approval (sy-scope-growth-cutoff-review-first) -----------


def _approved_to_checks() -> str:
    """The shipped table with reviewing's approved outcome sent to checking-after-fix."""
    text = shipped_text()
    at = text.index("[states.reviewing]\n")
    route = 'next = { approved = "merging", '
    end = text.index(route, at)
    assert text.count(route) == 1, "the shipped reviewing row changed"
    return (
        text[:end] + route.replace('"merging"', '"checking-after-fix"') + text[end + len(route) :]
    )


@requires_postgres
@pytest.mark.parametrize("table", ["approved-to-checks", "shipped"])
def test_growth_accepted_by_an_approval_is_not_told_again_whatever_state_it_led_to(
    tmp_path: pathlib.Path, table: str
) -> None:
    """CASE 1 (approved-to-checks): on a table whose reviewing sends an approval to
    checking-after-fix, fix round 1 grows the scope, the review of its diff accepts and
    approves, the head is checked and fails, and the fix rounds after it add nothing: the next
    review of a fix's diff is told of no growth. CASE 2 (shipped): the same sequence, as today (the
    approved head fails its checks while merging)."""
    adopted = _approved_to_checks() if table == "approved-to-checks" else None
    actions = {
        "build": "commit:feature.txt",
        "fix": "commit-growth-once:migrations/0002_fix_attempts.sql",
        "review": "review-growth-accept",
    }

    def reviews(w: World) -> list[dict[str, Any]]:
        return [b for b in w.ran if b["mode"] == "review"]

    async def scenario() -> None:
        async with world(tmp_path, adopted=adopted, actions=actions) as w:
            w.held = {"ITEM-1:fix"}
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                # The full review (findings) runs; the review of the growing fix's diff waits.
                await drive(w, service, lambda: _state(w) == "fixing", "the first fix sent")
                w.held = {"ITEM-1:review"}
                await drive(
                    w,
                    service,
                    lambda: _state(w) == "reviewing" and w.path("ITEM-1").count("fixing") == 1,
                    "the fix's diff in review",
                )
                _red_waived_head(w)  # the head it approves fails its checks after the approval
                w.held = set()
                await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "merged", path
            # The fixes after the approval (of the failed checks, then of the full review's
            # findings) add nothing: the next review of a fix's diff is told of no growth.
            assert path.count("fixing") == 3, path
            diffs = [r for r in reviews(w) if "fix-diff-review" in r["text"]]
            assert len(diffs) == 2, [r.get("scope_growth") for r in reviews(w)]
            grown = diffs[0]["scope_growth"]
            assert {i.split(":", 1)[0] for i in grown} == {"migration", "new-table", "retry"}
            assert not diffs[1].get("scope_growth"), diffs[1].get("scope_growth")
            if adopted is not None:
                at = path.index("reviewing", path.index("fixing"))
                assert path[at + 1] == "checking-after-fix", path

    asyncio.run(scenario())


def _approved_to_guarded_checks() -> str:
    """As _approved_to_checks, with the no-progress guard on checking-after-fix: an approval of
    a head checking-after-fix already checked goes to the decision (cause no-progress)."""
    text = _approved_to_checks()
    at = text.index("[states.checking-after-fix]\n") + len("[states.checking-after-fix]\n")
    return text[:at] + "progress = {}\n" + text[at:]


@requires_postgres
def test_growth_accepted_by_an_approval_the_progress_guard_redirects_is_not_told_again(
    tmp_path: pathlib.Path,
) -> None:
    """The finding scope-cutoff-skips-no-progress-approval: on a table whose reviewing sends an
    approval to checking-after-fix, which stops a round of no progress, the review of the
    growing fix's diff accepts and approves a head checking-after-fix already checked: the
    approval is recorded, its move's cause is no-progress (a decision). A person directs another
    fix, which adds nothing: the review of its diff is told of no growth."""
    actions = {
        "build": "commit:feature.txt",
        "fix": "commit-growth-once:migrations/0002_fix_attempts.sql",
        "review": "review-growth-accept",
    }

    async def scenario() -> None:
        async with world(tmp_path, adopted=_approved_to_guarded_checks(), actions=actions) as w:
            assert w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"]).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: _stopped(w), "the no-progress stop")
                item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
                assert item["question"]["cause"] == "no-progress", item["question"]
                path = w.path("ITEM-1")
                # The approval of the growing fix's diff, redirected by the progress guard.
                assert path[path.index("fixing") :][:5] == [
                    "fixing",
                    "checking-after-fix",
                    "merging",
                    "reviewing",
                    "decision",
                ], path
                held = len(path)
                sent = {"answer": "direct", "reason": "One more fix."}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body
                await drive(w, service, _ended_after(w, held), "the directed fix reviewed")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            assert after.count("fixing") == 1 and "reviewing" in after, after
            diffs = [b for b in w.ran if b["mode"] == "review" and "fix-diff-review" in b["text"]]
            assert len(diffs) == 2, [r.get("scope_growth") for r in diffs]
            grown = diffs[0]["scope_growth"]
            assert {i.split(":", 1)[0] for i in grown} == {"migration", "new-table", "retry"}
            # The directed fix adds nothing: its review is told of no growth.
            assert not diffs[1].get("scope_growth"), diffs[1].get("scope_growth")

    asyncio.run(scenario())


# sy-rebuild-review-keeps-open-findings: a review of the same commit its last verdict's open
# findings were raised on (a build that continued with no commit) closes none of them: each is
# carried forward with its kind, never answered by omission or by a `verified` list (R9).
def _same_head_reply(
    open_findings: list[dict[str, Any]], result: dict[str, Any], mask: Any = None
) -> Any:
    """The launcher's reply to a review of the head its last verdict was given on, whose Job
    ended with `result`: launched and observed as the lane runs it."""
    from sortyard.lane.worker import job_name
    from tests import test_lane_worker as lane

    with lane.world() as w:
        w.verdicts["ITEM-1"] = lane.HEAD
        w.findings["ITEM-1"] = open_findings
        w.mask = mask
        detail = {"head": lane.HEAD, "recorded": None, "outcomes": ["unanswered-after-fix"]}
        review = lane.call("ITEM-1", "reviewing", 6, detail=detail)
        launcher = w.launcher()
        launcher.launch(review)
        message = json.dumps({"head": lane.HEAD, **result}, separators=(",", ":"))
        w.cluster.finish(job_name(lane.TENANT, "ITEM-1", 6), message)
        return launcher.observe(review)


SECURITY = {"key": "token-in-log", "kind": "security", "text": "the token is logged"}
NAMING = {"key": "naming", "kind": "other", "text": "the name says nothing"}


@pytest.mark.parametrize("verified", [None, ["token-in-log"]])
def test_case_1_an_approval_of_the_same_commit_leaves_the_security_finding_open(
    verified: list[str] | None,
) -> None:
    """CASE 1 (and 5): the review of the rebuilt A approves, with or without naming the finding
    'verified': no merge; unanswered-after-fix, for a person, the finding held as security and
    recorded unanswered."""
    said = {"verified": verified} if verified is not None else {}
    reply = _same_head_reply([SECURITY], {"outcome": "approved", **said})
    assert reply["outcome"] == "unanswered-after-fix", reply
    assert [f["key"] for f in reply["detail"]["findings"]] == ["token-in-log"]
    assert reply["detail"]["findings"][0]["kind"] == "security"
    fix_diff = reply["detail"]["fix_diff"]
    assert (fix_diff["answered"], fix_diff["unanswered"]) == ([], [0]), fix_diff


def test_case_1_a_re_raise_as_other_on_the_same_commit_keeps_the_kind_security() -> None:
    """The same review raising the finding again as 'other' answers nothing: held as security."""
    again = {**SECURITY, "kind": "other"}
    reply = _same_head_reply(
        [SECURITY], {"outcome": "findings", "finding": again["key"], "findings": [again]}
    )
    assert reply["outcome"] == "unanswered-after-fix", reply
    assert {f["kind"] for f in reply["detail"]["findings"]} == {"security"}
    assert reply["detail"]["fix_diff"]["answered"] == []


ANCHORED = {**SECURITY, "repository": "walwarden/app", "file": "src/log.py"}


@pytest.mark.parametrize(
    "again",
    [
        {"key": "token-in-log", "kind": "data-loss", "text": "rows are lost", "file": "db.py"},
        {"key": "token-in-log", "kind": "other", "text": "fine now", "file": "other.py"},
        {"key": "token-in-log", "kind": "security", "text": "still logged", "file": "x.py"},
    ],
    ids=["as-data-loss", "as-other", "as-security"],
)
def test_case_1_a_same_commit_re_raise_never_replaces_the_carried_finding(
    again: dict[str, Any],
) -> None:
    """A review of the same commit re-raising the carried finding's key, under any kind, text or
    anchor, replaces nothing: the carried finding is held exactly as recorded (text, anchor and
    kind), and the re-raise is at most a new finding of its own."""
    reply = _same_head_reply(
        [ANCHORED], {"outcome": "findings", "finding": again["key"], "findings": [again]}
    )
    assert reply["outcome"] == "unanswered-after-fix", reply
    held = reply["detail"]["findings"]
    assert held.count(ANCHORED) == 1, held
    assert all(f == ANCHORED or f["text"] == again["text"] for f in held), held
    new = [f for f in [*held, *reply["detail"]["noticed"]] if f != ANCHORED]
    assert [f["kind"] for f in new] in ([again["kind"]], []), new
    assert reply["detail"]["fix_diff"]["answered"] == []


def test_case_2_a_carried_non_blocking_finding_stays_listed_beside_a_held_one() -> None:
    """With a security and a non-blocking finding open on the same commit, the hold lists both:
    the non-blocking one is not dropped by the hold (R9)."""
    reply = _same_head_reply([ANCHORED, NAMING], {"outcome": "approved"})
    assert reply["outcome"] == "unanswered-after-fix", reply
    assert reply["detail"]["findings"] == [ANCHORED, NAMING], reply


@pytest.mark.parametrize("verified", [None, ["naming"]])
def test_case_2_a_non_blocking_finding_is_carried_forward_and_stays_listed(
    verified: list[str] | None,
) -> None:
    """CASE 2: as CASE 1 with a non-blocking finding: the approval stands, nothing is marked
    answered, and the finding is carried unchanged on the approval (still listed on the item)."""
    said = {"verified": verified} if verified is not None else {}
    reply = _same_head_reply([NAMING], {"outcome": "approved", **said})
    assert reply["outcome"] == "approved", reply
    fix_diff = reply["detail"]["fix_diff"]
    assert (fix_diff["answered"], fix_diff["unanswered"]) == ([], [0]), fix_diff
    assert reply["detail"]["findings"] == [NAMING]
    assert "verified" not in reply["detail"]


# One key, one finding on the carry-forward path: an identical re-report is one finding, and a
# distinct one under a carried key gets a key of its own, so one keyed answer (a person's direct
# to a fixer) never marks two findings fixed (R9).
def test_a_same_commit_identical_re_report_is_one_finding() -> None:
    again = dict(ANCHORED)  # every identity field alike (one without an anchor is kept apart)
    reply = _same_head_reply(
        [ANCHORED], {"outcome": "findings", "finding": again["key"], "findings": [again]}
    )
    assert reply["outcome"] == "unanswered-after-fix", reply
    every = [*reply["detail"]["findings"], *reply["detail"]["noticed"]]
    assert every == [ANCHORED], every


@pytest.mark.parametrize("kind", ["security", "other"])
def test_a_distinct_report_under_a_carried_key_gets_a_key_of_its_own(kind: str) -> None:
    new = {"key": "token-in-log", "kind": kind, "text": "a second leak", "file": "b.py"}
    twice = {**new, "text": "a third leak", "file": "c.py"}
    reply = _same_head_reply(
        [ANCHORED], {"outcome": "findings", "finding": "token-in-log", "findings": [new, twice]}
    )
    assert reply["outcome"] == "unanswered-after-fix", reply
    every = [*reply["detail"]["findings"], *reply["detail"]["noticed"]]
    keys = [f["key"] for f in every]
    assert len(keys) == len(set(keys)) == 3, every
    assert ANCHORED in every  # the carried finding keeps its key, text, anchor and kind
    renamed = {f["text"]: f["key"] for f in every if f != ANCHORED}
    assert renamed == {"a second leak": "nf-r6-i0", "a third leak": "nf-r6-i1"}


def test_a_held_carried_finding_keeps_every_stored_field() -> None:
    """The held copy of a carried finding is the stored one, its doctrine rule included."""
    ruled = {**ANCHORED, "rule": "R9"}
    reply = _same_head_reply([ruled], {"outcome": "approved"})
    assert reply["outcome"] == "unanswered-after-fix", reply
    assert reply["detail"]["findings"] == [ruled], reply


def test_the_fix_diff_brief_redacts_the_stored_anchor_and_text() -> None:
    """The findings a new-commit review is handed reach its brief through the configured
    redaction (R7): a stored anchor or text it masks never reaches the brief as stored."""
    from sortyard.redaction import masked
    from tests import test_lane_worker as lane

    secret = "ghp_" + "A1b2C3d4" * 4
    stored = {
        "key": "token-in-log",
        "kind": "security",
        "text": f"logs {secret}",
        "repository": "walwarden/app",
        "file": f"conf/{secret}.env",
        "rule": "R9",
    }
    with lane.world() as w:
        w.verdicts["ITEM-1"] = "c" * 40  # the verdict was given on an earlier commit
        w.findings["ITEM-1"] = [stored]
        launcher = w.launcher()
        launcher._mask = masked
        review = lane.call("ITEM-1", "reviewing", 6, detail={"head": lane.HEAD})
        launcher.launch(review)
        made = lane._brief(w, "ITEM-1", 6)
        assert "fix-diff-review" in made["text"], made["text"]
        assert secret not in json.dumps(made), made["text"]
        assert "token-in-log" in made["text"] and "walwarden/app" in made["text"]
        assert w.findings["ITEM-1"] == [stored]  # kept as stored for carry-forward


def _new_commit_reply(
    open_findings: list[dict[str, Any]], result: dict[str, Any], mask: Any = None
) -> Any:
    """The launcher's reply to the fix-diff review of a new commit (the last verdict was given
    on an earlier one), whose Job ended with `result`: launched and observed as the lane runs it."""
    from sortyard.lane.worker import job_name
    from tests import test_lane_worker as lane

    with lane.world() as w:
        w.verdicts["ITEM-1"] = "c" * 40
        w.findings["ITEM-1"] = open_findings
        w.mask = mask
        detail = {"head": lane.HEAD, "outcomes": ["unanswered-after-fix"]}
        review = lane.call("ITEM-1", "reviewing", 7, detail=detail)
        launcher = w.launcher()
        launcher.launch(review)
        made = lane._brief(w, "ITEM-1", 7)
        message = json.dumps({"head": lane.HEAD, **result}, separators=(",", ":"))
        w.cluster.finish(job_name(lane.TENANT, "ITEM-1", 7), message)
        return made, launcher.observe(review)


def test_a_new_key_for_an_80_character_carried_key_survives_the_worker_and_holds() -> None:
    """The key a distinct re-report under an 80-character carried key gets fits the result
    worker's key limit: a reviewer that copies it from the next brief reports it unchanged by
    the worker's normalization, never as the carried key. With a non-blocking original and a
    security re-report, a later re-raise of the new key as `other` cannot approve (R9)."""
    from sortyard.services.worker import _finding

    long_key = "k" * 76 + "-end"
    assert len(long_key) == 80
    original = {"key": long_key, "kind": "other", "text": "the name says nothing"}
    leak = {"key": long_key, "kind": "security", "text": "the token is logged", "file": "b.py"}
    held = _same_head_reply(
        [original], {"outcome": "findings", "finding": long_key, "findings": [leak]}
    )
    assert held["outcome"] == "unanswered-after-fix", held
    every = held["detail"]["findings"]
    assert original in every, every
    (new,) = [f for f in every if f != original]
    assert new["kind"] == "security" and new["key"] == "nf-r6-i0", new
    # The worker normalizes a key the reviewer copies from its brief: it stays the new key.
    copied = _finding({"key": new["key"], "kind": "other", "text": "still logged"}, 180)
    assert copied["key"] == new["key"], (copied, new)
    # The fix-diff review of a new commit re-raises the new key as `other`: still security,
    # never approved, and the security finding is not marked answered.
    made, reply = _new_commit_reply(
        every, {"outcome": "findings", "finding": copied["key"], "findings": [copied]}
    )
    assert new["key"] in made["text"], made["text"]
    assert reply["outcome"] == "unanswered-after-fix", reply
    at = every.index(new)
    assert at not in reply["detail"]["fix_diff"]["answered"], reply["detail"]["fix_diff"]
    kinds = {f["key"]: f["kind"] for f in reply["detail"]["findings"]}
    assert kinds.get(new["key"]) == "security", reply["detail"]


@pytest.mark.parametrize(
    "key", ["k" * 80, "k" * 73 + "-" + "k" * 6, "a" * 74 + "-new-1", "nf-r6-i1", "nf-r5-i0"]
)
def test_every_new_key_is_its_own_after_the_worker_normalizes_it(key: str) -> None:
    """Whatever the carried key, each distinct re-report gets an opaque key of fixed safe parts,
    `nf-r<run>-i<index>`, that the worker and full-verdict redaction keep as they are and that
    differs from every carried and earlier new key; a reviewer's own key of that shape gets one
    too, so no two findings share a key."""
    from sortyard.lane.worker import _distinct_keys, _worker_key
    from sortyard.redaction import masked

    carried = [{"key": key, "kind": "other", "text": "t0"}]
    found = [{"key": key, "kind": "security", "text": f"t{n}"} for n in range(1, 4)]
    found.append({"key": "nf-r6-i1", "kind": "security", "text": "t4"})
    out, distinct = _distinct_keys({"findings": found}, carried, 6, True)
    keys = [f["key"] for f in out["findings"]]
    assert distinct, out
    if key == "nf-r6-i1":  # the carried key is one of this run's: the incoming are renamed past it
        assert keys == ["nf-r6-i0", "nf-r6-i2", "nf-r6-i3", "nf-r6-i4"], keys
    else:
        assert keys == ["nf-r6-i0", "nf-r6-i1", "nf-r6-i2", "nf-r6-i3"], keys
    assert all(_worker_key(k) == k and masked(k) == k and len(k) <= 24 for k in keys), keys
    assert all(key not in k for k in keys if not key.startswith("nf-")), keys
    assert len({key, *keys}) == 5, keys


def test_a_new_key_that_would_name_a_carried_finding_renames_the_incoming_one() -> None:
    """A carried key of the same run and place as a new one: the incoming finding is renamed
    past it, the carried one keeps its key, the reply answers nothing and a security finding
    stays held (R9)."""
    from sortyard.lane.worker import fix_diff_bounded

    carried = [{"key": "nf-r6-i0", "kind": "security", "text": "the token is logged"}]
    reply = {
        "outcome": "findings",
        "detail": {"findings": [{"key": "nf-r6-i0", "kind": "other", "text": "something else"}]},
    }
    out = fix_diff_bounded(reply, carried, ["unanswered-after-fix"], same_head=True, run=6)
    assert out is not None and out["outcome"] == "unanswered-after-fix", out
    assert out["detail"]["fix_diff"]["answered"] == [], out
    assert carried[0] in out["detail"]["findings"], out
    keys = [f["key"] for f in out["detail"]["findings"] + out["detail"]["noticed"]]
    assert sorted(keys) == ["nf-r6-i0", "nf-r6-i1"], keys


def _through_the_worker(head: str, findings: list[dict[str, Any]]) -> dict[str, Any]:
    """The result a review Job reports for a reviewer's `findings` verdict, as the lane reads it
    back: the result worker's verdict path (`_verdict`: normalization, packing and the whole
    result's full-verdict redaction), the whole result when one was kept beside the packed one."""
    from sortyard.services.worker import Whole, _verdict

    answer = json.dumps({"verdict": "findings", "findings": findings})
    out = _verdict(f"reviewed\n{answer}", head)
    whole = out.whole if isinstance(out, Whole) else out
    return {k: v for k, v in whole.items() if k != "full"}


@pytest.mark.parametrize(
    "carried_key",
    [
        "a-sk-0123456789abcdefghi",  # a suffix to it would read as a credential
        "logged-sk-" + "x" * 24,  # credential-shaped already
        "k" * 80,  # the worker's key limit
    ],
)
def test_a_credential_shaped_carried_key_and_a_re_raise_as_other_cannot_approve(
    carried_key: str,
) -> None:
    """The same-commit rebuild's review reports a distinct security finding under the carried
    key, through the complete worker verdict path (redaction included): it gets an opaque key
    `nf-r<run>-i<index>`, the carried finding keeps its key, and both are held. The fix-diff
    review of a new commit re-raises the new key as `other`, again through the worker: never
    approved, and the security finding is not answered (R9)."""
    from tests import test_lane_worker as lane

    original = {"key": carried_key, "kind": "other", "text": "the name says nothing"}
    leak = {"key": carried_key, "kind": "security", "text": "the token is logged", "file": "b.py"}
    result = _through_the_worker(lane.HEAD, [leak])
    held = _same_head_reply([original], result)
    assert held["outcome"] == "unanswered-after-fix", held
    every = held["detail"]["findings"]
    assert original in every, every
    (new,) = [f for f in every if f != original]
    assert new["kind"] == "security" and new["key"] == "nf-r6-i0", new
    again = _through_the_worker(lane.HEAD, [{"key": new["key"], "kind": "other", "text": "x"}])
    assert again["findings"][0]["key"] == new["key"], again
    made, reply = _new_commit_reply(every, again)
    assert new["key"] in made["text"], made["text"]
    assert reply["outcome"] == "unanswered-after-fix", reply
    assert every.index(new) not in reply["detail"]["fix_diff"]["answered"], reply["detail"]
    kinds = {f["key"]: f["kind"] for f in reply["detail"]["findings"]}
    assert kinds.get(new["key"]) == "security", reply["detail"]


def _packed_result(head: str, findings: list[dict[str, Any]]) -> dict[str, Any]:
    """The packed result a review Job's termination message carries for a reviewer's `findings`
    verdict (the result worker's `_verdict`), read as the result itself: its keys as reported."""
    from sortyard.services.worker import _verdict

    out = _verdict("reviewed\n" + json.dumps({"verdict": "findings", "findings": findings}), head)
    return {k: v for k, v in dict(out).items() if k != "full"}


def _full_verdict(head: str, findings: list[dict[str, Any]]) -> dict[str, Any]:
    """The whole result a review Job prints to its kept log, as the lane reads it back when the
    packed one was cut (`full`): every finding through the result worker, its keys and texts
    under full-verdict redaction."""
    from sortyard.services.worker import Whole, _verdict

    long = [{**f, "text": f["text"] + " " + "y" * 700} for f in findings]
    out = _verdict("reviewed\n" + json.dumps({"verdict": "findings", "findings": long}), head)
    assert isinstance(out, Whole), out  # cut to fit: the lane reads the whole one
    return {k: v for k, v in out.whole.items() if k != "full"}


@pytest.mark.parametrize("credential", ["leak-sk-" + "x" * 24, "sk-" + "q" * 30])
def test_a_security_finding_held_from_a_packed_result_and_re_raised_redacted_stays_open(
    credential: str,
) -> None:
    """A packed result keeps a credential-shaped key as reported; the whole result read back
    from the kept log masks it. A security finding held from the packed result of a same-commit
    review, re-raised in a redacted full verdict on the same head, stays open as security; and
    the fix-diff review of a new commit that re-raises it, redacted, as `other` cannot approve
    nor mark it answered (R9)."""
    from sortyard.redaction import masked
    from tests import test_lane_worker as lane

    leak = {"key": credential, "kind": "security", "text": "the token is logged", "file": "a.py"}
    packed = _packed_result(lane.HEAD, [leak])
    assert packed["findings"][0]["key"] == credential, packed  # packed: kept as reported
    held = _same_head_reply([NAMING], packed, masked)
    assert held["outcome"] == "unanswered-after-fix", held
    every = held["detail"]["findings"]
    (found,) = [f for f in every if f["kind"] == "security"]
    # The same head, again: the same finding re-raised in a redacted full verdict.
    full = _full_verdict(lane.HEAD, [{**leak, "kind": "other", "text": "still logged"}])
    assert full["findings"][0]["key"] == masked(credential) != credential, full
    again = _same_head_reply(every, full, masked)
    assert again["outcome"] == "unanswered-after-fix", again
    assert found in again["detail"]["findings"], again["detail"]
    assert again["detail"]["fix_diff"]["answered"] == [], again["detail"]
    # The fix-diff review of a new commit re-raises it, redacted, as `other`: never approved.
    still = again["detail"]["findings"]
    _, reply = _new_commit_reply(still, full, masked)
    assert reply["outcome"] == "unanswered-after-fix", reply
    assert still.index(found) not in reply["detail"]["fix_diff"]["answered"], reply["detail"]
    assert still.index(found) in reply["detail"]["fix_diff"]["unanswered"], reply["detail"]
    kinds = [f["kind"] for f in reply["detail"]["findings"] if f["text"].startswith("still")]
    assert kinds == ["security"], reply["detail"]


def test_a_new_key_is_found_past_more_than_a_thousand_occupied_ones() -> None:
    """With every one of the first 1,001 opaque keys of the run carried, a distinct report under
    a carried key still gets a key of its own, one that both verdict paths keep as it is: never
    its original key, and the carried finding keeps its own; a security finding stays held (R9)."""
    from sortyard.lane.worker import _distinct_keys, _worker_key, fix_diff_bounded
    from sortyard.redaction import masked

    carried = [{"key": f"nf-r6-i{n}", "kind": "other", "text": f"t{n}"} for n in range(1001)]
    carried.append({"key": "token-in-log", "kind": "other", "text": "the name says nothing"})
    leak = {"key": "token-in-log", "kind": "security", "text": "the token is logged"}
    out, distinct = _distinct_keys({"findings": [leak]}, carried, 6, True, masked)
    assert distinct, out
    (new,) = out["findings"]
    assert new["key"] == "nf-r6-i1001", new
    assert _worker_key(new["key"]) == new["key"] and masked(new["key"]) == new["key"]
    reply = {"outcome": "findings", "detail": {"findings": [leak]}}
    held = fix_diff_bounded(
        reply, carried, ["unanswered-after-fix"], same_head=True, run=6, mask=masked
    )
    assert held is not None and held["outcome"] == "unanswered-after-fix", held
    keys = [f["key"] for f in held["detail"]["findings"]]
    assert len(keys) == len(set(keys)) == len(carried) + 1, keys
    assert {"key": "nf-r6-i1001", **{k: v for k, v in leak.items() if k != "key"}} in held[
        "detail"
    ]["findings"]


def test_a_new_key_without_a_run_key_is_still_its_own() -> None:
    """When the run gives no opaque key (an invalid run), the report still gets one of its own,
    from a short hash of its identity, that both verdict paths keep as it is (R9)."""
    from sortyard.lane.worker import _distinct_keys, _worker_key
    from sortyard.redaction import masked

    carried = [{"key": "token-in-log", "kind": "other", "text": "the name says nothing"}]
    leak = {"key": "token-in-log", "kind": "security", "text": "the token is logged"}
    out, distinct = _distinct_keys({"findings": [leak, {**leak, "text": "x"}]}, carried, -1, True)
    keys = [f["key"] for f in out["findings"]]
    assert distinct and len(set(keys)) == 2 and "token-in-log" not in keys, keys
    assert all(_worker_key(k) == k and masked(k) == k and len(k) <= 24 for k in keys), keys


@pytest.mark.parametrize(
    "differs",
    [
        {"rule": "R7"},  # the same report under another doctrine rule
        {"file": None},  # the same report without the carried finding's anchor
        {"repository": "walwarden/app"},  # one with an anchor the carried finding lacks
    ],
)
def test_two_reports_that_differ_only_by_rule_or_anchor_are_both_kept(
    differs: dict[str, Any],
) -> None:
    """A report is dropped as one already held only when every identity field matches exactly,
    the rule and anchors included: a missing anchor is no wildcard. A report that differs from
    the carried security finding only by its rule or an anchor is kept, with a key of its own,
    and both are held (R9)."""
    from sortyard.lane.worker import fix_diff_bounded

    carried = {
        "key": "token-in-log",
        "kind": "security",
        "text": "the token is logged",
        "rule": "R9",
        "file": "a.py",
    }
    report = {k: v for k, v in {**carried, **differs}.items() if v is not None}
    reply = {"outcome": "findings", "detail": {"findings": [report]}}
    out = fix_diff_bounded(reply, [carried], ["unanswered-after-fix"], same_head=True, run=6)
    assert out is not None and out["outcome"] == "unanswered-after-fix", out
    every = out["detail"]["findings"]
    assert carried in every, every
    assert {**report, "key": "nf-r6-i0"} in every, every
    assert len(every) == 2, every
    # The same report exactly, every field alike, is one finding.
    same = {"outcome": "findings", "detail": {"findings": [dict(carried)]}}
    out = fix_diff_bounded(same, [carried], ["unanswered-after-fix"], same_head=True, run=6)
    assert out is not None and out["detail"]["findings"] == [carried], out
