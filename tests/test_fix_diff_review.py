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
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sortyard.kernel import policy as policies
from sortyard.kernel.item import MERGE_GATE_ENV, rules_of, send_request
from sortyard.kernel.states import (
    AUTO_DIRECT_LEVEL,
    Default,
    Limit,
    State,
    StateTable,
    StateTableError,
    design_stage_text,
    errors,
    load,
    shipped,
    shipped_text,
)
from sortyard.report import exit_report
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import CHECK, Service, World, drive, spec, world
from tests.test_item_workflow import OPERATOR, Fakes, kernel
from tests.worker_harness import git

ENDED = {"merged", "escalated", "withdrawn"}
# The shipped table, which has no auto-direct (sy-fix-diff-hold-auto-direct): a person at the
# first hold of a fix's diff review (CASE 5: as before).
BEFORE_AUTO = shipped_text()
AUTO_DIRECT = 'auto-direct = ["unanswered-after-fix"]\n'
_ALWAYS = 'always-person = { causes = ["no-progress", "output-unavailable"] }\n'


def with_auto_direct(text: str | None = None) -> str:
    """A project's own table that turns auto-direct on: the shipped one (or `text`) at rules
    level 10, its decision state naming unanswered-after-fix. Off in every shipped table."""
    text = shipped_text() if text is None else text
    assert text.count("\nversion = 9\n") == 1 and text.count(_ALWAYS) == 1
    return text.replace("\nversion = 9\n", "\nversion = 10\n").replace(
        _ALWAYS, _ALWAYS + AUTO_DIRECT
    )


AUTO = with_auto_direct()


@pytest.fixture
def adopts_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment names level 10 in its adopt setting: a project may adopt AUTO."""
    from sortyard import definitions

    monkeypatch.setenv(definitions.ADOPT_LEVEL_ENV, str(AUTO_DIRECT_LEVEL))


EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


def _no_id(finding: dict[str, Any]) -> dict[str, Any]:
    """A finding without the held ID the lane gave it (sy-held-findings-by-id)."""
    return {k: v for k, v in finding.items() if k != "id"}


def _state(w: World) -> str | None:
    return w.states().get("ITEM-1")


async def _run(
    tmp_path: pathlib.Path,
    review: str,
    check: Callable[[World, list[str]], None],
    adopted: str | None = BEFORE_AUTO,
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
        assert "fix-diff-review" in reviews[1]["text"] and reviews[1].get("held"), reviews[1]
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

    # Held by ID (sy-held-findings-by-id): a record before held IDs gives them by place.
    earlier = [{"key": "keep-me", "text": "t"}, {"key": "done", "text": "t"}]
    done = {"held_answers": {"H0.1": "done"}}
    found = {"head": "a" * 40, "findings": [{"id": "H0.0", "key": "keep-me", "text": "again"}]}
    kept = fix_diff_bounded({"outcome": "findings", "detail": {**found, **done}}, earlier, None)
    assert kept is not None and kept["outcome"] == "approved"
    assert kept["detail"]["fix_diff"]["answered"] == [1]
    assert kept["detail"]["fix_diff"]["unanswered"] == [0]
    new = {"head": "a" * 40, "findings": [{"key": "nit", "text": "new"}], **done}
    new["held_answers"] = {"H0.0": "kept", "H0.1": "done"}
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
    old: dict[str, Any] = {"head": "a" * 40, **done}
    old["findings"] = [{"id": "H0.0", "key": "keep-me", "text": "t", "kind": "security"}]
    held = fix_diff_bounded({"outcome": "findings", "detail": old}, earlier, None)
    assert held is not None and held["outcome"] == "unrunnable"
    assert held["detail"]["fix_diff"] == {
        "rule": "fix-diff-review", "earlier": 2, "answered": [1], "unanswered": [0],
    }  # fmt: skip
    # An earlier security finding re-raised but moved by the scope to `noticed` holds as well,
    # whether the diff review's verdict was findings or approve.
    grave = [{"key": "keep-me", "text": "t", "kind": "security"}, {"key": "done", "text": "t"}]
    outside: dict[str, Any] = {"head": "a" * 40, "findings": [], **done}
    outside["noticed"] = [{"id": "H0.0", "key": "keep-me", "text": "t"}]
    for verdict in ("findings", "approved"):
        hidden = fix_diff_bounded({"outcome": verdict, "detail": outside}, grave, None)
        assert hidden is not None and hidden["outcome"] == "unrunnable", verdict
        assert hidden["detail"]["fix_diff"]["unanswered"] == [0], verdict
    # A re-raised finding the scope moved to `noticed` is unanswered all the same.
    moved = {"head": "a" * 40, "findings": [], "noticed": [{"key": "keep-me", "text": "t"}]}
    out = fix_diff_bounded({"outcome": "approved", "detail": moved}, earlier, None)
    # Neither is answered by its ID: both stay open (sy-held-findings-by-id).
    assert out is not None and out["detail"]["fix_diff"]["unanswered"] == [0, 1]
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

    before = BEFORE_AUTO.replace(', unanswered-after-fix = "decision"', "")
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:  # the shipped table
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
            # By held ID and text, never by key (sy-held-findings-by-id).
            assert "The fix logs a token." in third and "Something to change." not in third

    asyncio.run(scenario())


def test_a_re_raised_earlier_security_finding_keeps_its_kind_in_the_hold() -> None:
    """A finding the first review called security, re-raised by the review of the fix under
    kind "other", is held as security: what a person's direct hands the fix, and what its
    answer is judged by."""
    from sortyard.lane.worker import fix_diff_bounded

    earlier = [{"key": "token-in-log", "text": "t", "kind": "security"}]
    again: dict[str, Any] = {"head": "a" * 40}
    again["findings"] = [{"id": "H0.0", "key": "token-in-log", "text": "u", "kind": "other"}]
    held = fix_diff_bounded({"outcome": "findings", "detail": again}, earlier, None)
    assert held is not None and held["outcome"] == "unrunnable"
    # The held finding itself, by its ID (sy-held-findings-by-id), with its first kind.
    assert held["detail"]["findings"] == [
        {"id": "H0.0", "key": "token-in-log", "text": "t", "kind": "security"}
    ]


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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:  # the shipped table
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


def _follow_design(w: World, text: str | None = None) -> None:
    """The design workflow: followed as shipped, or adopted as `text`."""
    body = {"follow": "design-stage", "reason": "the design workflow"}
    if text is not None:
        body = {"text": text, "reason": "the design workflow"}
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
            _follow_design(w, design_stage_text(BEFORE_AUTO))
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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

    held = {"key": "k", "id": "H3.0"}
    reply = {"outcome": "findings", "detail": {"head": "a" * 40, "findings": [held]}}
    once = [{"findings": [{"key": "k", "id": "H3.0"}]}]
    twice = [*once, {"findings": [{"key": "k", "id": "H3.0"}, {"key": "j", "id": "H3.1"}]}]
    takes = ["approved", "findings", "repeat-finding"]
    assert repeat_finding(reply, once, takes) is None
    assert repeat_finding(reply, twice, ["approved", "findings"]) is None
    found = repeat_finding(reply, twice, takes, fresh="H9.")
    assert found is not None and found["outcome"] == "repeat-finding"
    assert found["detail"]["repeated"] == [0] and len(found["detail"]["history"]) == 2
    assert found["detail"]["findings"] == [{"key": "k", "id": "H3.0", "repeated": True}]
    # sy-held-findings-by-id: a new report (the lane's fresh ID) whose key two rounds were sent
    # is no repeat: it is a finding of its own, never matched by its key.
    new = {
        "outcome": "findings",
        "detail": {"head": "a" * 40, "findings": [{"key": "k", "id": "H9.0"}]},
    }
    assert repeat_finding(new, twice, takes, fresh="H9.") is None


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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
    old = {"id": "H1.0", "key": "k", "kind": "security", "text": "leak " + secret}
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
    async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=RECHECK_ACTIONS) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=RECHECK_ACTIONS) as w:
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
    text = BEFORE_AUTO.replace('review = { blocking = ["security", "data-loss"] }\n', "", 1)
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
    text = BEFORE_AUTO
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
            (BEFORE_AUTO, True),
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=GROWTH_ACTIONS) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=GROWTH_ACTIONS) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=GROWTH_ACTIONS) as w:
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
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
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


@requires_postgres
def test_a_plain_retry_after_a_scope_waive_and_a_refusal_holds_its_security_finding(
    tmp_path: pathlib.Path,
) -> None:
    """plain-scope-waive-bypasses-hold (R9): after the waive (which leaves no finding open),
    the head fails its checks and is fixed; the review of the fix's diff is refused, and the
    plain retry after it reports a security finding. The item has had its fix round, so the
    finding goes to a person (`unanswered-after-fix`), never to another automatic fixer."""

    async def scenario() -> None:
        actions = {**GROWTH_ACTIONS, "review": "review-growth-accept-then-refuse-plain"}
        async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
            service = Service(w)
            try:
                await _held_on_growth(w, service)
                held = len(w.path("ITEM-1"))
                _red_waived_head(w)
                _answer(w, "waive")
                await drive(w, service, _ended_after(w, held), "the plain retry's stop")
            finally:
                await service.kill()
            after = w.path("ITEM-1")[held:]
            assert after[-1] == "escalated" and after.count("fixing") == 1, after
            assert "merged" not in after, after
            reviews = [b for b in w.ran if b["mode"] == "review"]
            assert [b.get("brief") for b in reviews].count("plain") == 1, reviews
            assert reviews[-1].get("brief") == "plain", reviews[-1]
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            holds = [r for r in runs if r["detail"].get("cause") == "unanswered-after-fix"]
            assert [f["kind"] for f in holds[-1]["detail"]["findings"]] == ["security"], holds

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


# sy-fix-diff-hold-auto-direct (I140, owner intent I132): a security or data-loss finding the
# review of a fix's diff holds no longer waits for a person the first time. A table whose
# decision state sets auto-direct = ["unanswered-after-fix"] (a project's level 10 table: no
# shipped table sets it) answers direct
# itself, once per item, and the fix is handed the held findings whole; a second hold on the
# item reaches a person, as before.


def _fixes(w: World) -> list[dict[str, Any]]:
    return [b for b in w.ran if b["mode"] == "fix"]


def _decisions(w: World) -> list[dict[str, Any]]:
    events = w.timeline("ITEM-1")
    return [e["facts"]["decision"] for e in events if e["transition"].get("from") == "decision"]


@requires_postgres
def test_a_held_fix_diff_review_goes_straight_back_to_fixing_with_its_findings_and_merges(
    tmp_path: pathlib.Path, adopts_auto: None
) -> None:
    """CASES 1-3. The review of the first fix's diff holds a security finding the fix
    introduced: the table answers direct in the same pass (no escalated stay, the slot kept),
    the second fix is handed that finding whole (key, kind, file, text), the review of its diff
    approves, and the item merges."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        assert "escalated" not in path and "admitted" not in path[path.index("fixing") :], path
        first_fix = path.index("fixing")
        held = path.index("reviewing", first_fix)
        # From the held review through the decision to the second fix, in the same pass.
        assert path[held : held + 3] == ["reviewing", "decision", "fixing"], path
        assert path.count("fixing") == 2 and path.count("reviewing") == 3, path
        (auto,) = [d for d in _decisions(w) if d.get("answer") == "direct"]
        assert auto["source"] == "table", auto
        assert auto["question"]["outcome"] == "unanswered-after-fix", auto
        # CASE 2: the second fix gets the held review's findings whole, as data.
        second = _fixes(w)[1]
        assert [_no_id(f) for f in second["finding"]["findings"]] == [
            {"key": "leak", "kind": "security", "file": "fix.txt",
             "text": "The fix logs a token."},
        ], second  # fmt: skip
        assert second["answers"] == [{"key": "leak", "kind": "security"}], second
        assert "The fix logs a token." in second["text"]
        # CASE 3: the review of the second fix's diff is a fix-diff review of that finding.
        third = [b for b in w.ran if b["mode"] == "review"][2]["text"]
        assert "fix-diff-review" in third and "The fix logs a token." in third, third

    asyncio.run(_run(tmp_path, "review-introduce-security-then-approve", check, adopted=AUTO))


def _slot(w: World) -> dict[str, Any]:
    reply = w.api.ws("GET", "/pickup-preview?project_id=proj-a", "viewer")
    assert reply.status == 200, reply.body
    (held,) = [s for s in reply.body["slots"] if s["item_id"] == "ITEM-1"]
    return dict(held)


@requires_postgres
def test_the_automatic_direct_keeps_the_items_slot_grant_through_to_the_second_fix(
    tmp_path: pathlib.Path, adopts_auto: None
) -> None:
    """CASE 1, as an operator reads it: the item's slot grant in the pickup preview during the
    first fix is the very grant it holds during the fix the table's direct sends it to (no
    re-queue, no new grant)."""
    actions = {
        "build": "commit:feature.txt",
        "fix": "commit:fix.txt",
        "review": "review-introduce-security-then-approve",
    }

    def reviews(w: World) -> int:
        return len([b for b in w.ran if b["mode"] == "review"])

    async def scenario() -> None:
        async with world(tmp_path, adopted=AUTO, actions=actions) as w:
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) == "fixing", "the first fix")
                first = _slot(w)
                assert first["state"] == "fixing", first
                await drive(
                    w,
                    service,
                    lambda: (_state(w) == "fixing" and reviews(w) >= 2) or _state(w) in ENDED,
                    "the second fix",
                )
                assert _state(w) == "fixing", w.path("ITEM-1")
                second = _slot(w)
                assert second["state"] == "fixing", second
                assert second["granted_at"] == first["granted_at"], (first, second)
                assert second["lane"] == first["lane"], (first, second)
                await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
                assert _state(w) == "merged", w.path("ITEM-1")
            finally:
                await service.kill()

    asyncio.run(scenario())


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


_LEAK = {"key": "leak", "kind": "security", "file": "fix.txt", "text": "The fix logs a token."}


def _held(dropped: Any = 0, **more: Any) -> dict[str, Any]:
    """A review of a fix's diff held as unanswered-after-fix (rule fix-diff-review), its report
    proven whole by a worker's explicit count of 0 left out (`whole`, set by the lane)."""
    detail = {"rule": "fix-diff-review", "head": HELD, "findings": [_LEAK], "whole": "count"}
    return {"outcome": "unanswered-after-fix", "detail": {**detail, **more, "dropped": dropped}}


def _through_hold(
    table: StateTable,
    held: dict[str, Any],
    before: dict[str, Any] | None = None,
    policy: policies.Policy | None = None,
) -> tuple[Fakes, str]:
    """An item on `table` whose fix's diff review holds `held`: where it ends. `before`: the
    replies of the stage states a stage table runs before building. `policy`: the item's pinned
    decision policy, deciding each question as the lane runtime's decide step does (none: the
    decision service has no answer)."""
    fakes = Fakes(
        script={
            **{state: list(replies) for state, replies in (before or {}).items()},
            "reviewing": [
                {"outcome": "findings", "detail": {"head": LEAD, "findings": [_LEAK]}},
                held,
                {"outcome": "approved", "detail": {"head": REPAIRED}},
            ],
            # The merge adapter sends each fix's head to the review of its diff (T2).
            "merging": [
                {"outcome": "unreviewed", "detail": {"head": HELD}},
                {"outcome": "unreviewed", "detail": {"head": REPAIRED}},
                {"outcome": "merged", "detail": {"head": REPAIRED}},
            ],
        }
    )
    if policy is not None:

        def decide(question: Any) -> Any:
            fakes.questions.append(question)
            reply = policy.decide(question)
            if reply is None:
                return None
            extra = policies.detail(question, reply["answer"])
            return reply if extra is None else {**reply, "detail": extra}

        fakes.decide = decide  # type: ignore[method-assign]
    ended: list[str] = []

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            await k.start(table=table)
            for _ in range(2000):
                if fakes.states() and fakes.states()[-1] in ("escalated", "merged"):
                    break
                await asyncio.sleep(0.01)
            ended.append(fakes.states()[-1])

    asyncio.run(scenario())
    return fakes, ended[0]


@pytest.mark.parametrize(
    "cut",
    [
        {"dropped": 2},  # findings left out to fit
        {"dropped": None},  # a report that does not say it is whole
        {"fix_diff": {"rule": "fix-diff-review", "earlier": 1, "answered": [], "unknown": [0]}},
        # A report with dropped 0 but no proof: a worker before the count (texts trimmed, every
        # key kept), recorded 0 by a kernel that defaulted it.
        {"whole": None},
        {"whole": "said-so"},  # no proof the lane sets
        {"whole": "digest", "dropped": 3},  # read back whole, yet said to have left some out
    ],
)
def test_a_fix_diff_hold_not_read_whole_is_never_answered_by_the_table(
    cut: dict[str, Any],
) -> None:
    """R9: a held review of a fix's diff whose report was not whole (findings left out, the
    worker's overflow slot, or earlier findings whose answer is unknown) holds for a person at
    the first hold though the table sets auto-direct: the next fix would be handed only what
    the report kept, and its approval could merge the item with the rest unanswered."""
    held = _held(**({"dropped": 0} | cut))
    fakes, ended = _through_hold(load(AUTO), held)
    assert ended == "escalated" and fakes.states().count("fixing") == 1, fakes.states()
    overflow = _held()
    overflow["detail"]["findings"] = [_LEAK, {"key": "more-blocking-findings", "text": "more"}]
    fakes, ended = _through_hold(load(AUTO), overflow)
    assert ended == "escalated" and fakes.states().count("fixing") == 1, fakes.states()


def test_the_tables_direct_goes_to_the_fix_of_the_review_that_held_never_the_build() -> None:
    """A table that gives its review no review rules (no `review` key) still holds fix-diff
    reviews: the table's own direct goes to that review's fix Job, handed the held findings,
    not to the build `@fix` leads to before a review the table knows of."""
    text = AUTO.replace('review = { blocking = ["security", "data-loss"] }\n', "", 1)
    table = load(text)
    assert "reviewing" not in rules_of(table).review
    assert table.states["decision"].auto_direct == ("unanswered-after-fix",)
    fakes, ended = _through_hold(table, _held())
    states = fakes.states()
    assert ended == "merged", states
    held = [n for n, s in enumerate(states) if s == "reviewing"][1]
    assert states[held : held + 3] == ["reviewing", "decision", "fixing"], states
    assert states.count("building") == 1, states
    assert fakes.calls_for("fixing")[-1]["detail"]["findings"] == [_LEAK]


# A level 10 table that gives its review no review rules (no `review` key, so no `reviewed`
# marker on its reviewing state): its reviewer still holds fix-diff reviews.
AUTO_BARE = AUTO.replace('review = { blocking = ["security", "data-loss"] }\n', "", 1)


@requires_postgres
def test_a_table_without_review_metadata_adopted_and_admitted_sends_the_hold_to_a_fix(
    tmp_path: pathlib.Path, adopts_auto: None
) -> None:
    """Review finding 3 of run 6, as a user meets it: a workspace adopts (POST
    /definitions/state-table/versions) a level 10 table with auto-direct whose review omits the
    optional review metadata, an item is admitted on it, and the worker's review of the first
    fix's diff holds a finding. The Job that runs next is a fix, not a build, and its brief
    carries the held finding whole; the review of its diff approves and the item merges."""
    assert AUTO_BARE != AUTO and "reviewing" not in rules_of(load(AUTO_BARE)).review

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        assert "escalated" not in path, path
        assert path.count("building") == 1, path
        held = path.index("reviewing", path.index("fixing"))
        assert path[held : held + 3] == ["reviewing", "decision", "fixing"], path
        (auto,) = [d for d in _decisions(w) if d.get("answer") == "direct"]
        assert auto["source"] == "table", auto
        # The Job after the held review's is a fix, handed the held findings as data.
        modes = [b["mode"] for b in w.ran]
        second_review = [n for n, m in enumerate(modes) if m == "review"][1]
        assert modes[second_review + 1] == "fix", modes
        assert modes.count("build") == 1, modes
        nxt = w.ran[second_review + 1]
        assert [_no_id(f) for f in nxt["finding"]["findings"]] == [_LEAK], nxt
        assert "The fix logs a token." in nxt["text"], nxt["text"]

    async def scenario() -> None:
        await _run(tmp_path, "review-introduce-security-then-approve", check, adopted=AUTO_BARE)

    asyncio.run(scenario())


@requires_postgres
def test_a_second_held_fix_diff_review_on_the_item_goes_to_a_person(
    tmp_path: pathlib.Path, adopts_auto: None
) -> None:
    """CASE 4. The review of the directed fix's diff holds again: the item goes to escalated,
    the question offering the unanswered-after-fix answers, as before the key."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated", path
        assert path.count("fixing") == 2, path
        # The first hold: the table's direct; the second: a person, as before the key.
        sources = [(d["answer"], d["source"]) for d in _decisions(w)]
        assert sources[0] == ("direct", "table") and sources[1][0] == "escalate", sources
        assert [d["question"]["outcome"] for d in _decisions(w)[:2]] == [
            "unanswered-after-fix", "unanswered-after-fix",
        ]  # fmt: skip
        item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
        assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]
        offered = shipped().states["decision"].answers["unanswered-after-fix"]
        assert set(offered) <= set(item["question"]["answers"]), item["question"]

    asyncio.run(_run(tmp_path, "review-introduce-security", check, adopted=AUTO))


@requires_postgres
def test_a_table_without_auto_direct_escalates_at_the_first_hold(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 5. A table without the key behaves as before: the first hold reaches a person."""
    without = shipped_text()  # no shipped table sets the key

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated" and path.count("fixing") == 1, path
        assert all(d["answer"] != "direct" for d in _decisions(w))

    asyncio.run(_run(tmp_path, "review-introduce-security-then-approve", check, adopted=without))


@pytest.mark.parametrize(
    "rule",
    [
        # A cause a person always answers (always-person), and one the table may not answer.
        (_ALWAYS, _ALWAYS.replace('"output-unavailable"', '"output-unavailable", "outcome"')),
        (
            'causes = ["no-progress", "output-unavailable"] }\n' + _ALWAYS,
            'causes = ["no-progress", "output-unavailable", "outcome"] }\n' + _ALWAYS,
        ),
    ],
)
def test_a_cause_a_person_must_answer_is_never_sent_to_a_fix_by_the_tables_direct(
    rule: tuple[str, str],
) -> None:
    """R9: with the hold's cause under always-person or not-by-table, the first hold escalates
    to a person though the table sets auto-direct, and no second fix runs: the table's direct
    leads to a fix only when it is the final answer."""
    text = AUTO.replace(*rule)
    assert text != AUTO
    fakes, ended = _through_hold(load(text), _held())
    assert ended == "escalated", fakes.states()
    assert fakes.states().count("fixing") == 1 and len(fakes.calls_for("fixing")) == 1


def test_only_a_report_the_lane_proves_whole_is_answered_by_the_tables_direct() -> None:
    """R9, from the worker's report to the decision: a review result that counts what it left
    out (the current worker says `dropped: 0`) is proven whole, and its hold goes back to fixing;
    one from a worker before the count (no `dropped`: it may have trimmed texts and kept every
    key) is not, nor one that only claims to be, and its hold goes to a person."""
    from sortyard.lane.worker import fix_diff_bounded, outcome_of
    from sortyard.services import worker as entry

    verdict = {"verdict": "findings", "findings": [_LEAK]}
    sent = entry._verdict(json.dumps(verdict), HELD)
    assert sent["dropped"] == 0, sent  # the current worker says so, 0 too
    legacy = {k: v for k, v in sent.items() if k != "dropped"}
    takes = ["unanswered-after-fix"]
    held_by: dict[str, Any] = {}
    for name, result in (
        ("counted", sent),
        ("legacy", legacy),
        ("claimed", {**legacy, "whole": "digest"}),
        ("cut", {**sent, "dropped": 2}),
    ):
        read = outcome_of("reviewing", json.dumps(result), 0.0)
        assert read is not None and read["outcome"] == "findings", (name, read)
        held = fix_diff_bounded(read, [], takes)
        assert held is not None and held["outcome"] == "unanswered-after-fix", (name, held)
        held_by[name] = held
    assert held_by["counted"]["detail"]["whole"] == "count"
    for name in ("legacy", "claimed", "cut"):
        assert "whole" not in held_by[name]["detail"], (name, held_by[name])
    fakes, ended = _through_hold(load(AUTO), held_by["counted"])
    assert ended == "merged" and fakes.states().count("fixing") == 2, fakes.states()
    for name in ("legacy", "claimed", "cut"):
        fakes, ended = _through_hold(load(AUTO), held_by[name])
        assert ended == "escalated" and fakes.states().count("fixing") == 1, name


def test_a_report_read_back_whole_by_its_digest_is_proven_whole() -> None:
    """The proof a cut report gets once the lane reads its whole result back from the kept log
    by its digest: the hold goes back to fixing with every finding."""
    held = _held(dropped=None, whole="digest")
    fakes, ended = _through_hold(load(AUTO), held)
    assert ended == "merged" and fakes.states().count("fixing") == 2, fakes.states()


class _KeptLog:
    """The parts of a lane worker `Launcher._whole` reads: the Job's kept log, a clock."""

    def __init__(self, lines: list[tuple[str, str]]) -> None:
        self._lines = lines

    def _full_log(self, *_: Any) -> list[tuple[str, str]]:
        return self._lines

    @staticmethod
    def _clock() -> float:
        return 0.0


def _push_step(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> tuple[str, list[tuple[str, str]]]:
    """The worker entry point's `push` step on a review of a fix's diff whose agent answered
    `answer` (its report packed by the worker's own `_verdict` and `_with_accepted`, as `push`
    packs it): the termination message it wrote, and the lines it printed to the Job's log."""
    from sortyard.lane.jobs import RESULT_CONTAINER
    from sortyard.services import worker as entry

    brief = {"mode": "review", "agent": "true", "scope_growth": ["x"], "branch": "b"}
    (tmp_path / "brief.json").write_text(json.dumps(brief))
    monkeypatch.setenv(entry.BRIEF_ENV, str(tmp_path / "brief.json"))
    monkeypatch.setenv(entry.RESULT_ENV, str(tmp_path / "termination"))
    monkeypatch.setenv(entry.WORK_ENV, str(tmp_path))
    monkeypatch.setenv(entry.STATE_ENV, str(tmp_path))

    def push(*_: Any) -> dict[str, Any]:
        verdict = entry._verdict(answer, HELD)
        accepted = entry._accepted_growth(answer)
        assert accepted
        return {**entry._with_accepted(verdict, accepted), "ran": True}

    monkeypatch.setattr(entry, "push", push)
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda text, **_: printed.append(str(text)))
    assert entry.main(["push"]) == 0
    message = (tmp_path / "termination").read_text()
    return message, [(RESULT_CONTAINER, line) for line in printed]


def test_a_report_scope_growth_pushes_over_budget_is_read_back_whole_or_goes_to_a_person(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9 (auto-direct-incomplete-review): the review of a fix's diff holds a security finding
    and accepts scope growth whose ids push its report over the termination message's budget,
    so the message's finding text is cut after the worker packed the findings. The message
    then says it was cut and names the whole result's digest, never `dropped: 0` alone: the
    lane reads the whole result back from the kept log, the table's direct hands the second fix
    the finding's whole text, and the item merges. Without the kept log's whole result the
    hold goes to a person."""
    from sortyard.kernel.item import RESULT_UNREADABLE
    from sortyard.lane.worker import Launcher, fix_diff_bounded, outcome_of
    from sortyard.services import worker as entry

    text = "The fix logs the deploy token to the job output. " * 11  # under TEXT_LIMIT: not cut
    finding = {"key": "leak", "kind": "security", "file": "fix.txt", "text": text.strip()}
    ids = [f"scope-growth:{n}:" + "p" * 160 for n in range(entry.GROWTH_LIMIT + 6)]
    answer = json.dumps(
        {"verdict": "findings", "findings": [finding], "scope-growth-accepted": ids}
    )
    assert not isinstance(entry._verdict(answer, HELD), entry.Whole)  # whole as `_verdict` packs it
    message, log = _push_step(tmp_path, monkeypatch, answer)
    sent = json.loads(message)
    assert sent["outcome"] == "findings" and len(message.encode()) <= entry.RESULT_BUDGET
    assert sent["findings"][0]["text"] != finding["text"], "the text was not cut"
    assert sent["clipped"] is True and sent["full"]["findings"] == 1, sent
    # Read as the message says alone, the report is not whole by its count.
    takes = ["findings", RESULT_UNREADABLE, "unanswered-after-fix"]
    stay = {"tenant": "t", "item": "ITEM-1", "dispatch": 1, "state": "reviewing",
            "detail": {"outcomes": takes}}  # fmt: skip
    read = outcome_of("reviewing", message, 0.0)
    assert read is not None and "whole" not in read["detail"], read
    # The lane reads the whole result back from the kept log by its digest.
    got = Launcher._whole(_KeptLog(log), stay, "job", message, read)  # type: ignore[arg-type]
    assert got["outcome"] == "findings" and got["detail"]["whole"] == "digest", got
    assert got["detail"]["findings"] == [finding], got["detail"]["findings"]
    held = fix_diff_bounded(got, [], ["unanswered-after-fix"])
    assert held is not None and held["outcome"] == "unanswered-after-fix", held
    fakes, ended = _through_hold(load(AUTO), dict(held))
    assert ended == "merged" and fakes.states().count("fixing") == 2, fakes.states()
    assert fakes.calls_for("fixing")[-1]["detail"]["findings"] == [finding]
    # The kept log without the whole result: a person, never the table's direct.
    gone = Launcher._whole(_KeptLog([]), stay, "job", message, read)  # type: ignore[arg-type]
    assert gone["outcome"] == RESULT_UNREADABLE, gone
    unproven = fix_diff_bounded(read, [], ["unanswered-after-fix"])
    assert unproven is not None and "whole" not in unproven["detail"], unproven
    fakes, ended = _through_hold(load(AUTO), dict(unproven))
    assert ended == "escalated" and fakes.states().count("fixing") == 1, fakes.states()


#: A valid pinned policy that answers direct to every question: what moved an unreadable review
#: to fixing without its findings (review-result-lost-on-repack).
_DIRECTS = policies.Policy(rules=({"answer": "direct", "reverse": "Answer again."},))


def _nine_security_findings(key: int) -> list[dict[str, str]]:
    """Nine security findings of a review of a fix's diff, each text long enough that the
    worker packs them to fit, each key `key` characters past its number."""
    return [
        {
            "key": f"leak-{n}-" + "k" * key,
            "kind": "security",
            "file": f"fix{n}.txt",
            "text": (f"Finding {n}: the fix logs the deploy token to the job output. " * 9).strip(),
        }
        for n in range(9)
    ]


def _review_stay(table: StateTable) -> dict[str, Any]:
    """A reviewing stay sent the outcomes `table`'s reviewing state takes, as the kernel sends
    them."""
    takes = sorted(set(table.states["reviewing"].next))
    return {"tenant": "t", "item": "ITEM-1", "dispatch": 1, "state": "reviewing",
            "detail": {"outcomes": takes}}  # fmt: skip


@pytest.mark.parametrize(
    ("key", "ids", "size"),
    [(45, 8, 190), (60, 8, 180), (0, 16, 190)],
    # the digest is what pushes the packed report over; the report is over before it; not
    # even the digest fits beside the accepted ids
    ids=["digest-repack", "over-before-digest", "digest-does-not-fit"],
)
def test_a_findings_report_never_ends_as_a_failure_it_is_read_back_or_goes_to_a_person(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, key: int, ids: int, size: int
) -> None:
    """R9 (review-result-lost-on-repack): a review of a fix's diff holds nine security findings
    and accepts scope growth ids (eight from the scope scanner, or the most an answer may list).
    The worker's `push` never turns the valid report into a failure (exit 1, no digest): it
    exits 0 with either a findings message naming the whole result's digest, which the lane
    reads back whole from the kept log, or, when not even the digest fits, a result-unreadable
    message naming the kept log, which the lane puts to a person, never an ordinary failed
    review and never the table's direct."""
    from sortyard.kernel.item import RESULT_UNREADABLE
    from sortyard.lane.worker import Launcher, fix_diff_bounded, outcome_of, unreadable_result
    from sortyard.services import worker as entry

    findings = _nine_security_findings(key)
    accepted = [f"scope-growth:{n}:" + "p" * size for n in range(ids)]
    answer = json.dumps(
        {"verdict": "findings", "findings": findings, "scope-growth-accepted": accepted}
    )
    message, log = _push_step(tmp_path, monkeypatch, answer)  # asserts exit 0
    sent = json.loads(message)
    assert len(message.encode()) <= entry.RESULT_BUDGET
    assert sent["outcome"] != entry.FAILED, sent
    assert sent["full"]["findings"] == 9, sent  # the digest is on the message either way
    table = load(AUTO)
    stay = _review_stay(table)
    read = outcome_of("reviewing", message, 0.0, stay["detail"])
    if sent["outcome"] == "findings":
        assert read is not None and "whole" not in read["detail"], read
        got = Launcher._whole(_KeptLog(log), stay, "job", message, read)  # type: ignore[arg-type]
        assert got["outcome"] == "findings" and got["detail"]["whole"] == "digest", got
        assert [f["key"] for f in got["detail"]["findings"]] == [f["key"] for f in findings]
        held = fix_diff_bounded(got, [], ["unanswered-after-fix"])
        assert held is not None and held["outcome"] == "unanswered-after-fix", held
        fakes, ended = _through_hold(table, dict(held))
        assert ended == "merged" and fakes.states().count("fixing") == 2, fakes.states()
        assert len(fakes.calls_for("fixing")[-1]["detail"]["findings"]) == 9
        return
    # Not even the digest fits: unreadable, naming the kept log and the digest.
    assert sent["outcome"] == entry.RESULT_UNREADABLE and sent["head"] == HELD, sent
    assert sent["log"]["container"] == "push" and any(
        line.startswith(entry.FULL_MARKER) for _, line in log
    ), log
    assert read is None  # never an ordinary review outcome
    stop = unreadable_result("reviewing", message, stay, "job")
    assert stop is not None and "kept log of job" in stop["detail"]["reason"], stop
    assert stop["outcome"] in (RESULT_UNREADABLE, "unanswered-after-fix"), stop
    # The lane reads the whole report back by the digest first and answers from it: the nine
    # findings, whole, held by the fix-diff rule, go to the second fix.
    got = Launcher._whole(_KeptLog(log), stay, "job", message, stop)  # type: ignore[arg-type]
    assert got["outcome"] == "findings" and got["detail"]["whole"] == "digest", got
    back = got["detail"]["findings"]
    assert [f["key"] for f in back] == [f["key"].rstrip("-") for f in findings], back
    assert all(f["kind"] == "security" and f["text"] for f in back), back
    held = fix_diff_bounded(got, [], ["unanswered-after-fix"])
    assert held is not None and held["outcome"] == "unanswered-after-fix", held
    fakes, ended = _through_hold(table, dict(held), policy=_DIRECTS)
    assert ended == "merged" and fakes.states().count("fixing") == 2, fakes.states()
    assert len(fakes.calls_for("fixing")[-1]["detail"]["findings"]) == 9
    # Only a report the kept log cannot give back is the person's stop, whatever the policy.
    gone = Launcher._whole(_KeptLog([]), stay, "job", message, stop)  # type: ignore[arg-type]
    assert gone["outcome"] == RESULT_UNREADABLE, gone
    fakes, ended = _through_hold(table, dict(gone), policy=_DIRECTS)
    assert ended == "escalated" and fakes.states().count("fixing") == 1, fakes.states()


@pytest.mark.parametrize("stage", ["shipped", "spec-stage", "design-stage"])
def test_a_shipped_table_puts_the_first_held_fix_diff_review_to_a_person(stage: str) -> None:
    """CASE 5, on the definitions as shipped: the shipped, spec-stage and design-stage tables do
    not carry auto-direct (the lead's decision: a project's own table adopts it), so a held fix's
    diff review, though its report is proven whole, escalates to a person at the first hold and
    no second fix runs. The same hold on a project table that names auto-direct goes back to
    fixing once, with the held findings, and merges on the second review's approval."""
    from sortyard.kernel import states

    text = {
        "shipped": shipped_text(),
        "spec-stage": states.spec_stage_text(),
        "design-stage": states.design_stage_text(),
    }[stage]
    assert "auto-direct" not in text.split("version = ", 1)[1]
    # The stage a stage table runs first ends on to building.
    before = {
        "specifying": [{"outcome": "specified", "detail": {"head": LEAD}}],
        "designing": [{"outcome": "not-risky", "detail": {"head": LEAD}}],
    }
    fakes, ended = _through_hold(load(text), _held(), before)
    assert ended == "escalated" and fakes.states().count("fixing") == 1, fakes.states()
    fakes, ended = _through_hold(load(with_auto_direct(text)), _held(), before)
    assert ended == "merged" and fakes.states().count("fixing") == 2, fakes.states()
    assert fakes.calls_for("fixing")[-1]["detail"]["findings"] == [_LEAK]


def test_no_policy_answers_an_unreadable_review_result_a_person_does() -> None:
    """review-result-lost-on-repack (R9): a review result no one could read whole
    (result-unreadable) is escalated by any policy before its rules are read, whatever they
    answer, so the item never reaches a fix without its findings; a person's request on the
    escalated question is a request, decided by the rules as before."""
    unread = {"state": "reviewing", "cause": "outcome", "outcome": "result-unreadable"}
    assert _DIRECTS.decide(unread) == {
        "answer": "escalate",
        "reverse": policies.PERSON_ONLY_REVERSE,
    }
    assert policies.shipped().decide(unread)["answer"] == "escalate"  # type: ignore[index]
    held = {"state": "reviewing", "cause": "outcome", "outcome": "unanswered-after-fix"}
    assert _DIRECTS.decide(held) == {"answer": "direct", "reverse": "Answer again."}
    asked = {"state": "escalated", "cause": "request", "outcome": None,
             "request": {"answer": "direct", "via": policies.CHECKED}}  # fmt: skip
    assert _DIRECTS.decide(asked) == {"answer": "direct", "reverse": "Answer again."}


def _level_9_without_unreadable() -> StateTable:
    """A level 9 table from before result-unreadable: the shipped one with the outcome taken
    out of its reviewing state and its not-by-table list (so the lane falls back to
    unanswered-after-fix for an unreadable review result)."""
    text = shipped_text()
    assert "\nversion = 9\n" in text
    text = text.replace(' result-unreadable = "decision",', "")
    text = text.replace(', "result-unreadable"]', "]")
    assert "result-unreadable" not in text
    return load(text)


def test_an_unreadable_result_on_a_table_before_its_name_still_stops_for_a_person(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9 (review-result-lost-on-repack): on a level 9 table without result-unreadable, a review
    of a fix's diff holds nine security findings and accepts eight long scope ids, too big even
    for its digest; the kept log is unavailable. The lane's fallback outcome
    (unanswered-after-fix) is marked person-only, so a valid pinned policy answering direct does
    not answer it: the item stops for a person and no fixer is sent without the findings."""
    from sortyard.lane.worker import Launcher, outcome_of, unreadable_result
    from sortyard.services import worker as entry

    table = _level_9_without_unreadable()
    assert "result-unreadable" not in table.states["reviewing"].next
    findings = _nine_security_findings(0)
    accepted = [f"scope-growth:{n}:" + "\u00e9" * 200 for n in range(8)]
    answer = json.dumps(
        {"verdict": "findings", "findings": findings, "scope-growth-accepted": accepted}
    )
    message, _ = _push_step(tmp_path, monkeypatch, answer)
    sent = json.loads(message)
    assert sent["outcome"] == entry.RESULT_UNREADABLE, sent
    stay = _review_stay(table)
    assert outcome_of("reviewing", message, 0.0, stay["detail"]) is None
    stop = unreadable_result("reviewing", message, stay, "job")
    assert stop is not None and stop["outcome"] == "unanswered-after-fix", stop
    gone = Launcher._whole(_KeptLog([]), stay, "job", message, stop)  # type: ignore[arg-type]
    assert gone["outcome"] == "unanswered-after-fix", gone
    assert gone["detail"][policies.PERSON_ONLY_MARK] is True, gone
    question = {"state": "reviewing", "cause": "outcome", **gone}
    assert _DIRECTS.decide(question)["answer"] == "escalate"  # type: ignore[index]
    fakes, ended = _through_hold(table, dict(gone), policy=_DIRECTS)
    assert ended == "escalated", fakes.states()
    assert fakes.states().count("fixing") == 1, fakes.states()  # only the first fix


def _routing_held_to_fixing(text: str) -> str:
    """`text` with its reviewing state routing unanswered-after-fix straight to fixing."""
    routed = text.replace('unanswered-after-fix = "decision",', 'unanswered-after-fix = "fixing",')
    assert routed != text
    return routed


def test_check_definition_refuses_a_held_review_routed_on_without_the_decision() -> None:
    """R9 (review-result-lost-on-repack): checkDefinition refuses a table whose review routes
    unanswered-after-fix (or result-unreadable) to anything but a decision: straight to fixing,
    a fixer would be sent without the held findings."""
    level_9 = shipped_text().replace(' result-unreadable = "decision",', "")
    level_9 = level_9.replace(', "result-unreadable"]', "]")
    with pytest.raises(StateTableError, match="unanswered-after-fix must lead to a decision"):
        load(_routing_held_to_fixing(level_9))
    shipped = shipped_text().replace(
        'result-unreadable = "decision",', 'result-unreadable = "fixing",'
    )
    with pytest.raises(StateTableError, match="result-unreadable must lead to a decision"):
        load(shipped)
    assert errors(_routing_held_to_fixing(shipped_text()))


def test_an_unreadable_result_stops_for_a_person_whatever_the_pinned_table_routes_it_to(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9 (review-result-lost-on-repack): a level 9 table without result-unreadable, pinned
    before checkDefinition refused it, routes unanswered-after-fix straight to fixing. A review
    of a fix's diff holds nine security findings and accepts eight long scope ids, too big even
    for its digest; the kept log is unavailable. The person-only mark is read before the route:
    the item stops at the decision for a person, and no second fixer is sent without the
    findings, whatever the pinned policy answers."""
    from sortyard.lane.worker import Launcher, unreadable_result

    table = _level_9_without_unreadable()
    reviewing = table.states["reviewing"]
    routed = replace(reviewing, next={**reviewing.next, "unanswered-after-fix": "fixing"})
    table = replace(table, states={**table.states, "reviewing": routed})
    assert table.states["reviewing"].next["unanswered-after-fix"] == "fixing"
    findings = _nine_security_findings(0)
    accepted = [f"scope-growth:{n}:" + "é" * 200 for n in range(8)]
    answer = json.dumps(
        {"verdict": "findings", "findings": findings, "scope-growth-accepted": accepted}
    )
    message, _ = _push_step(tmp_path, monkeypatch, answer)
    stay = _review_stay(table)
    stop = unreadable_result("reviewing", message, stay, "job")
    assert stop is not None and stop["outcome"] == "unanswered-after-fix", stop
    gone = Launcher._whole(_KeptLog([]), stay, "job", message, stop)  # type: ignore[arg-type]
    assert gone["detail"][policies.PERSON_ONLY_MARK] is True, gone
    for policy in (_DIRECTS, None):
        fakes, ended = _through_hold(table, dict(gone), policy=policy)
        assert ended == "escalated", fakes.states()
        states = fakes.states()
        assert states.count("fixing") == 1, states  # only the first fix, never one without
        held_at = states.index("fixing") + 1
        assert "decision" in states[held_at:], states  # the decision, then the person


def _unreadable_held(table: StateTable, tmp_path: pathlib.Path, monkeypatch: Any) -> dict[str, Any]:
    """The lane's reply for a fix-diff review on `table` too big even for its digest (nine
    security findings, eight long scope ids), its kept log unavailable: marked person-only."""
    from sortyard.lane.worker import Launcher, unreadable_result

    answer = json.dumps(
        {
            "verdict": "findings",
            "findings": _nine_security_findings(0),
            "scope-growth-accepted": [f"scope-growth:{n}:" + "é" * 200 for n in range(8)],
        }
    )
    message, _ = _push_step(tmp_path, monkeypatch, answer)
    stay = _review_stay(table)
    stop = unreadable_result("reviewing", message, stay, "job")
    assert stop is not None, message
    gone = Launcher._whole(_KeptLog([]), stay, "job", message, stop)  # type: ignore[arg-type]
    assert gone["detail"][policies.PERSON_ONLY_MARK] is True, gone
    return dict(gone)


def test_an_unreadable_result_on_a_pin_with_no_decision_holds_for_a_person(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9 (review-result-lost-on-repack): a level 9 table pinned with no decision state, its
    review routing unanswered-after-fix straight to fixing. A fix's diff review too big even
    for its digest, its kept log unavailable, puts the item in the state the person owns
    (cause person-stop: an ask, giving the lane slot back, where a person withdraws or answers
    it): no second fixer is dispatched, with or without findings."""
    from sortyard.kernel.item import PERSON_STOP

    table = _level_9_without_unreadable()
    states = {
        name: replace(s, decision=False, owner=None) if s.decision else s
        for name, s in table.states.items()
    }
    reviewing = states["reviewing"]
    states["reviewing"] = replace(
        reviewing, next={**reviewing.next, "unanswered-after-fix": "fixing"}
    )
    table = replace(table, states=states)
    assert not any(s.decision for s in table.states.values())
    held = _unreadable_held(table, tmp_path, monkeypatch)
    assert held["outcome"] == "unanswered-after-fix", held
    fakes = Fakes(
        script={
            "reviewing": [
                {"outcome": "findings", "detail": {"head": LEAD, "findings": [_LEAK]}},
                held,
            ],
            "merging": [{"outcome": "unreviewed", "detail": {"head": HELD}}],
        }
    )

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            await k.start(table=table)
            for _ in range(2000):
                if any(e.get("cause") == PERSON_STOP for e in fakes.events):
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.3)  # nothing more comes after the stop

    asyncio.run(scenario())
    stop = [e for e in fakes.events if e.get("cause") == PERSON_STOP]
    assert len(stop) == 1, fakes.events
    # The stop is a state the person owns (an ask), whose stay gives the lane slot back.
    assert stop[0]["state"] == "escalated" and stop[0]["releases"] is True, stop
    assert fakes.events[-1] is stop[0], fakes.states()
    assert fakes.states().count("fixing") == 1, fakes.states()  # only the first fix
    assert len(fakes.calls_for("fixing")) == 1
    assert len(fakes.calls_for("reviewing")) == 2  # the stop dispatches no review again


def _review_defaulting_to_fixing(table: StateTable) -> StateTable:
    """`table` with its review taking none of the lane's fallback outcomes for an unreadable
    result (result-unreadable, unanswered-after-fix, unrunnable) and defaulting to fixing."""
    reviewing = table.states["reviewing"]
    takes = {
        o: to
        for o, to in reviewing.next.items()
        if o not in ("result-unreadable", "unanswered-after-fix", "unrunnable")
    }
    default = Default("to", "fixing", to="fixing")
    routed = replace(reviewing, next=takes, default=default)
    return replace(table, states={**table.states, "reviewing": routed})


def test_check_definition_refuses_a_review_with_no_fallback_that_defaults_to_a_fix() -> None:
    """R9 (review-result-lost-on-repack): checkDefinition refuses a review that takes none of
    the lane's fallback outcomes for an unreadable result and defaults to fixing."""
    text = shipped_text()
    line = next(x for x in text.splitlines() if x.startswith('next = { approved = "merging"'))
    cut = line
    for gone in (
        ' unrunnable = "decision",',
        ' unanswered-after-fix = "decision",',
        ' result-unreadable = "decision",',
    ):
        cut = cut.replace(gone, "")
    text = text.replace(line, cut).replace(
        'default = { retry = 2, then = "decision", action = "review-failed" }',
        'default = { to = "fixing", action = "review-failed" }',
    )
    text = text.replace(', "result-unreadable"]', "]")
    with pytest.raises(StateTableError, match="may not default to 'fixing'"):
        load(text)


def test_an_unreadable_result_on_a_review_defaulting_to_fixing_stops_for_a_person(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9 (review-result-lost-on-repack): on a table pinned before checkDefinition refused it,
    whose review takes none of the fallback outcomes and defaults to fixing, the lane gives an
    unreadable fix-diff result unrunnable, marked person-only. It is never passed over nor
    turned into an ordinary failure that the default sends to a fixer: the item stops at the
    decision for a person, whatever the pinned policy answers."""
    table = _review_defaulting_to_fixing(shipped())
    held = _unreadable_held(table, tmp_path, monkeypatch)
    assert held["outcome"] == "unrunnable", held
    for policy in (_DIRECTS, None):
        fakes, ended = _through_hold(table, dict(held), policy=policy)
        assert ended == "escalated", fakes.states()
        states = fakes.states()
        assert states.count("fixing") == 1, states  # only the first fix
        assert states[states.index("fixing") + 1 :].count("decision") >= 1, states


def _without_unanswered_after_fix(unrunnable: str) -> StateTable:
    """A level 9 table pinned before checkDefinition refused it: its review takes neither
    result-unreadable nor unanswered-after-fix, and routes unrunnable to `unrunnable`."""
    table = _level_9_without_unreadable()
    reviewing = table.states["reviewing"]
    takes = {o: to for o, to in reviewing.next.items() if o != "unanswered-after-fix"}
    routed = replace(reviewing, next={**takes, "unrunnable": unrunnable})
    return replace(table, states={**table.states, "reviewing": routed})


def test_a_held_security_finding_never_reaches_fixing_through_unrunnable() -> None:
    """R9: on a table without unanswered-after-fix the lane gives a fix-diff hold of a security
    finding as unrunnable, marked person-only, and a table routing unrunnable to fixing does not
    send it there: the item stops for a person, whatever the pinned policy answers.
    checkDefinition refuses such a table."""
    from sortyard.lane.worker import fix_diff_bounded

    reply = {"outcome": "findings", "detail": {"head": HELD, "findings": [_LEAK], "dropped": 0}}
    takes = list(_without_unanswered_after_fix("fixing").states["reviewing"].next)
    held = fix_diff_bounded(reply, [_LEAK], takes)
    assert held is not None and held["outcome"] == "unrunnable", held
    assert held["detail"][policies.PERSON_ONLY_MARK] is True, held
    table = _without_unanswered_after_fix("fixing")
    for policy in (_DIRECTS, None):
        fakes, ended = _through_hold(table, dict(held), policy=policy)
        assert ended == "escalated", fakes.states()
        assert fakes.states().count("fixing") == 1, fakes.states()  # only the first fix
    text = shipped_text()
    line = next(x for x in text.splitlines() if x.startswith('next = { approved = "merging"'))
    cut = line.replace(' unanswered-after-fix = "decision",', "")
    cut = cut.replace('unrunnable = "decision"', 'unrunnable = "fixing"')
    assert cut != line
    with pytest.raises(StateTableError, match="may not lead unrunnable"):
        load(text.replace(line, cut))


def test_a_held_review_the_table_does_not_answer_goes_by_the_person_route() -> None:
    """A held fix-diff review not eligible for auto-direct (its report not proven whole) on a
    pinned table whose on-repeat answer is rebuild: the item goes to the person (escalated) by
    the decision's person route, never to building."""
    table = shipped()
    decision = table.states["decision"]
    assert decision.default is not None
    default = replace(decision.default, on_repeat="rebuild")
    table = replace(table, states={**table.states, "decision": replace(decision, default=default)})
    fakes, ended = _through_hold(table, _held(dropped=None), policy=None)
    assert ended == "escalated", fakes.states()
    assert fakes.states().count("building") == 1, fakes.states()  # never built again
    assert fakes.states().count("fixing") == 1, fakes.states()


def test_a_history_the_base_workflow_recorded_replays_under_the_current_code() -> None:
    """Replay safety: an item the release before this change ran (tests/item_pre_person_stop)
    on a pinned table that routes unrunnable straight to fixing took a person-only hold to a
    second fix. The current code, serving it from there, replays that history as it ran (the
    person's stop is behind PERSON_STOP_PATCH, which the history did not record) and finishes
    the item: no replay defect."""
    from sortyard.engine.testing import local_engine
    from sortyard.kernel import item as current_item
    from sortyard.kernel.item import send_outcome, start_item
    from tests import item_pre_person_stop
    from tests.test_item_workflow import SILENT, Kernel, replayed_to_the_end, serving

    table = _without_unanswered_after_fix("fixing")
    held = {
        "outcome": "unrunnable",
        "detail": {"head": HELD, "reason": "unreadable", policies.PERSON_ONLY_MARK: True},
    }
    fakes = Fakes(
        script={
            "reviewing": [
                {"outcome": "findings", "detail": {"head": LEAD, "findings": [_LEAK]}},
                held,
                {"outcome": "approved", "detail": {"head": REPAIRED}},
            ],
            "merging": [
                {"outcome": "unreviewed", "detail": {"head": HELD}},
                {"outcome": "unreviewed", "detail": {"head": REPAIRED}},
                SILENT,
            ],
        }
    )

    async def scenario() -> Any:
        async with local_engine() as local:
            engine = local.engine
            old = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, item_pre_person_stop):
                identifier = await start_item(engine, "BASE", tenant="acme", table=table)
                while len(fakes.calls_for("merging")) < 3:
                    await asyncio.sleep(0.05)
                await old.idle_in(identifier, "merging")
            async with serving(engine, fakes, current_item):
                await send_outcome(engine, identifier, state="merging", outcome="merged")
                return await replayed_to_the_end(engine, identifier)

    ended = asyncio.run(asyncio.wait_for(scenario(), 120))
    assert (ended.status, ended.defect) == ("completed", None)
    assert fakes.states().count("fixing") == 2, fakes.states()  # the base's path, as it ran


_TICK = timedelta(milliseconds=200)  # a stay limit that passes within the test


def _timed_to_fixing(state: Any) -> Any:
    """`state` with a short timer whose default sends the item to fixing."""
    return replace(
        state,
        limit=Limit("duration", "200ms", duration=_TICK),
        default=Default("to", "fixing", to="fixing"),
    )


def _after_timer(table: StateTable, held: dict[str, Any], stop: str) -> Fakes:
    """An item on `table` whose fix's diff review holds `held`: run until it enters `stop`, then
    well past `stop`'s timer."""
    fakes = Fakes(
        script={
            "reviewing": [
                {"outcome": "findings", "detail": {"head": LEAD, "findings": [_LEAK]}},
                held,
                {"outcome": "approved", "detail": {"head": REPAIRED}},
            ],
            "merging": [
                {"outcome": "unreviewed", "detail": {"head": HELD}},
                {"outcome": "unreviewed", "detail": {"head": REPAIRED}},
                {"outcome": "merged", "detail": {"head": REPAIRED}},
            ],
        }
    )

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            await k.start(table=table)
            for _ in range(2000):
                if stop in fakes.states():
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(_TICK.total_seconds() * 6)  # the timer passes, several times

    asyncio.run(scenario())
    return fakes


_UNREADABLE = {
    "outcome": "unanswered-after-fix",
    "detail": {"head": HELD, "reason": "unreadable", policies.PERSON_ONLY_MARK: True},
}


def test_a_person_only_stop_on_a_pin_with_no_decision_outlasts_its_timer() -> None:
    """R9 (review-result-lost-on-repack): a level 9 pin with no decision state, accepted before
    this fix, whose person-owned escalated stay times out to fixing. A person-only hold takes
    the item reviewing -> escalated; the timer passes: still escalated, no fixer dispatched.
    Only a person leaves that stay; its timer and default are not applied."""
    table = _level_9_without_unreadable()
    states = {
        name: replace(s, decision=False, owner=None) if s.decision else s
        for name, s in table.states.items()
    }
    states["escalated"] = _timed_to_fixing(states["escalated"])
    table = replace(table, states=states)
    fakes = _after_timer(table, dict(_UNREADABLE), "escalated")
    states_seen = fakes.states()
    assert states_seen[-1] == "escalated", states_seen
    assert states_seen.count("fixing") == 1, states_seen  # only the first fix
    assert len(fakes.calls_for("fixing")) == 1


@pytest.mark.parametrize("held", [dict(_UNREADABLE), _held(dropped=None)])
def test_a_person_only_stop_by_an_on_repeat_wait_defaulting_to_fixing_outlasts_its_timer(
    held: dict[str, Any],
) -> None:
    """R9: a table whose decision has no person route, its on-repeat answer a wait whose timer
    defaults to fixing. A person-only hold (an unreadable result; a held security finding the
    table does not answer) goes reviewing -> decision -> that wait; the timer passes: still
    waiting, no fixer dispatched."""
    table = shipped()
    decision = table.states["decision"]
    assert decision.default is not None
    default = replace(decision.default, on_repeat="wait")
    next_ = {a: ("waiting" if to == "escalated" else to) for a, to in decision.next.items()}
    states = {
        **table.states,
        "decision": replace(decision, default=default, next=next_),
        "waiting": _timed_to_fixing(table.states["waiting"]),
    }
    table = replace(table, states=states)
    assert not any(
        table.states[to].owner == "person"
        for to in decision.next.values()
        if to in table.states and to != "escalated"
    )
    fakes = _after_timer(table, held, "waiting")
    states_seen = fakes.states()
    assert states_seen[-1] == "waiting", states_seen
    assert states_seen.count("fixing") == 1, states_seen  # only the first fix
    assert len(fakes.calls_for("fixing")) == 1


_EXPIRY = timedelta(seconds=3)  # long enough to change the code serving the item before it fires


def _level_9_timed_wait(wait: str) -> StateTable:
    """A level 9 table accepted by checkDefinition (no result-unreadable): its decision's
    on-repeat answer leads to `wait`, whose timer (_EXPIRY) defaults to fixing."""
    table = _level_9_without_unreadable()
    decision = table.states["decision"]
    assert decision.default is not None
    states = dict(table.states)
    if wait != "escalated":
        default = replace(decision.default, on_repeat="wait")
        next_ = {a: (wait if to == "escalated" else to) for a, to in decision.next.items()}
        states["decision"] = replace(decision, default=default, next=next_)
    states[wait] = replace(
        states[wait],
        limit=Limit("duration", "3s", duration=_EXPIRY),
        default=Default("to", "fixing", to="fixing"),
    )
    return replace(table, states=states)


#: The legacy form of an unreadable review result: the lane before PERSON_ONLY_MARK gave it as
#: unrunnable (on a table naming neither result-unreadable nor unanswered-after-fix) with only
#: the head and the reason, no findings and no mark.
_LEGACY_UNREADABLE = {
    "outcome": "unrunnable",
    "detail": {"head": HELD, "reason": "the review's whole result could not be read"},
}


@pytest.mark.parametrize("wait", ["waiting", "escalated"])
@pytest.mark.parametrize(
    "held",
    [dict(_UNREADABLE), _held(dropped=None), dict(_LEGACY_UNREADABLE)],
    ids=["unreadable", "held", "legacy-unreadable"],
)
def test_a_person_only_stop_entered_under_the_base_code_is_held_when_its_timer_fires_after(
    wait: str, held: dict[str, Any]
) -> None:
    """R9 (review-result-lost-on-repack), checked at expiry: a level 9 item whose fix's diff
    review is person-only (an unreadable result; a held security finding; the legacy form of an
    unreadable result, unrunnable with only its head and reason) entered its on-repeat
    wait under the base code (tests/item_pre_person_stop), its timer armed, defaulting to
    fixing. The current code is deployed, and the timer fires: the item stays in the wait, no
    second fixer is dispatched and no request is made on its behalf. The history replays with
    no defect."""
    from sortyard.engine.testing import local_engine
    from sortyard.kernel import item as current_item
    from sortyard.kernel.item import start_item
    from tests import item_pre_person_stop
    from tests.test_item_workflow import Kernel, serving

    table = _level_9_timed_wait(wait)
    fakes = Fakes(
        script={
            "reviewing": [
                {"outcome": "findings", "detail": {"head": LEAD, "findings": [_LEAK]}},
                held,
                # The legacy unreadable result: the base answers it resume (back to the review)
                # and reaches the on-repeat wait when the review gives it again.
                *([dict(held)] if held["outcome"] == "unrunnable" else []),
            ],
            "merging": [{"outcome": "unreviewed", "detail": {"head": HELD}}],
        }
    )

    async def scenario() -> Any:
        async with local_engine() as local:
            engine = local.engine
            old = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, item_pre_person_stop):
                identifier = await start_item(engine, "BASE", tenant="acme", table=table)
                await old.idle_in(identifier, wait)
            async with serving(engine, fakes, current_item):
                await asyncio.sleep(_EXPIRY.total_seconds() * 2)  # the timer passes
                return await engine.recorded(identifier)

    recorded = asyncio.run(asyncio.wait_for(scenario(), 120))
    assert recorded.defect is None, recorded
    assert recorded.status == "running", recorded
    states = fakes.states()
    # Still held for a person: in the wait (a marked person-only stop, held at expiry), or at
    # the person's stop the fix's dispatch sends it to (the legacy form, which the expiry does
    # not classify: its default's fix has nothing to fix, so it is held at dispatch).
    assert states[-1] in (wait, "escalated"), states
    assert len(fakes.calls_for("fixing")) == 1  # only the first fix: no second fixer
    assert not any(e.get("cause") == "request" for e in fakes.events), fakes.events


@pytest.mark.parametrize(
    "held", [dict(_UNREADABLE), dict(_LEGACY_UNREADABLE)], ids=["unreadable", "legacy-unreadable"]
)
def test_a_base_history_whose_timer_took_the_default_replays_as_it_ran(
    held: dict[str, Any],
) -> None:
    """Replay safety of the expiry hold (EXPIRY_HOLD_PATCH): an item whose person-only wait's
    timer took the default to fixing under the base code (tests/item_pre_person_stop) replays
    that path under the current code, with no defect, and finishes."""
    from sortyard.engine.testing import local_engine
    from sortyard.kernel import item as current_item
    from sortyard.kernel.item import send_outcome, start_item
    from tests import item_pre_person_stop
    from tests.test_item_workflow import SILENT, Kernel, replayed_to_the_end, serving

    table = _level_9_timed_wait("waiting")
    fakes = Fakes(
        script={
            "reviewing": [
                {"outcome": "findings", "detail": {"head": LEAD, "findings": [_LEAK]}},
                held,
                *([dict(held)] if held["outcome"] == "unrunnable" else []),  # resume, then again
                {"outcome": "approved", "detail": {"head": REPAIRED}},
            ],
            "merging": [
                {"outcome": "unreviewed", "detail": {"head": HELD}},
                {"outcome": "unreviewed", "detail": {"head": REPAIRED}},
                SILENT,
            ],
        }
    )

    async def scenario() -> Any:
        async with local_engine() as local:
            engine = local.engine
            old = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, item_pre_person_stop):
                identifier = await start_item(engine, "BASE", tenant="acme", table=table)
                while len(fakes.calls_for("merging")) < 3:
                    await asyncio.sleep(0.05)
                await old.idle_in(identifier, "merging")
            async with serving(engine, fakes, current_item):
                await send_outcome(engine, identifier, state="merging", outcome="merged")
                return await replayed_to_the_end(engine, identifier)

    ended = asyncio.run(asyncio.wait_for(scenario(), 120))
    assert (ended.status, ended.defect) == ("completed", None)
    states = fakes.states()
    assert states.count("fixing") == 2, states  # the base's path: its default sent a fix
    assert states[states.index("waiting") + 1] == "fixing", states


def test_a_legacy_unrunnable_on_a_review_with_no_review_metadata_is_held_when_its_timer_fires() -> (
    None
):
    """R9 (review-result-lost-on-repack), the reviewer's case: a level 9 table accepted by
    checkDefinition whose reviewing state is the reviewer's but names no review metadata (no
    `review.blocking`). Under the base code (tests/item_pre_person_stop) its fix's diff review
    gives the legacy unreadable form, unrunnable with only its head and reason, and the item
    enters the decision's on-repeat wait, whose timer defaults to fixing. The current code is
    deployed and the timer fires: no second fixer is dispatched, the item is held at a person's
    stop, and no request is made on its behalf."""
    from sortyard.engine.testing import local_engine
    from sortyard.kernel import item as current_item
    from sortyard.kernel.item import start_item
    from tests import item_pre_person_stop
    from tests.test_item_workflow import Kernel, serving

    table = _level_9_timed_wait("waiting")
    table = replace(
        table, states={**table.states, "reviewing": replace(table.states["reviewing"], review=None)}
    )
    assert table.states["reviewing"].owner == "reviewer"
    assert "reviewing" not in rules_of(table).review
    held = dict(_LEGACY_UNREADABLE)
    fakes = Fakes(
        script={
            "reviewing": [
                {"outcome": "findings", "detail": {"head": LEAD, "findings": [_LEAK]}},
                held,
                dict(held),  # the base answers the first resume; the second reaches the wait
            ],
            "merging": [{"outcome": "unreviewed", "detail": {"head": HELD}}],
        }
    )

    async def scenario() -> Any:
        async with local_engine() as local:
            engine = local.engine
            old = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            async with serving(engine, fakes, item_pre_person_stop):
                identifier = await start_item(engine, "BASE", tenant="acme", table=table)
                await old.idle_in(identifier, "waiting")
            async with serving(engine, fakes, current_item):
                await asyncio.sleep(_EXPIRY.total_seconds() * 2)  # the timer passes
                return await engine.recorded(identifier)

    recorded = asyncio.run(asyncio.wait_for(scenario(), 120))
    assert recorded.defect is None, recorded
    assert recorded.status == "running", recorded
    states = fakes.states()
    assert states[-1] == "escalated", states  # held at the person's stop
    assert len(fakes.calls_for("fixing")) == 1, states  # only the first fix
    assert not any(e.get("cause") == "request" for e in fakes.events), fakes.events


def test_a_table_default_into_fixing_with_no_findings_holds_the_item_for_a_person() -> None:
    """R9, at fixer dispatch: whatever route leads to a fix, a fix stay never opens with nothing
    to fix and no person's direction. A table whose waiting stay defaults to fixing when its
    timer passes, entered with an empty findings list: the item goes to the person's stop
    (escalated) and stays there past any timer; no fixer is dispatched."""
    table = shipped()
    table = replace(
        table,
        states={**table.states, "waiting": _timed_to_fixing(table.states["waiting"])},
    )
    fakes = Fakes(
        script={
            # On to the wait, whose timer passes and whose default sends the item to fixing.
            "building": [{"outcome": "capacity", "detail": {"head": LEAD, "findings": []}}],
        }
    )

    async def scenario() -> None:
        async with kernel(fakes, table) as k:
            await k.start(table=table)
            for _ in range(2000):
                if "escalated" in fakes.states() or fakes.calls_for("fixing"):
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(_TICK.total_seconds() * 6)  # well past any timer

    asyncio.run(scenario())
    states = fakes.states()
    assert fakes.calls_for("fixing") == [], states  # no fixer with nothing to fix
    assert states[-1] == "escalated", states
    escalated = [e for e in fakes.events if e.get("state") == "escalated"][-1]
    assert escalated["cause"] == "person-stop", escalated


def test_a_person_only_result_goes_to_a_person_whatever_the_table_lists_for_auto_direct() -> None:
    """R9 (person-only-auto-direct-bypass): person-only first, always. A level 10 table whose
    decision lists unrunnable in auto-direct, and a newly recorded fix-diff result with a whole
    security finding marked person_only: the decision checks the mark before auto-direct, any
    policy or default, so no second fixer is dispatched and the item goes to a person. The same
    for a marked unanswered-after-fix, which the table would otherwise answer direct."""
    table = load(AUTO)
    decision = table.states["decision"]
    listed = replace(decision, auto_direct=("unanswered-after-fix", "unrunnable"))
    table = replace(table, states={**table.states, "decision": listed})
    assert table.version == AUTO_DIRECT_LEVEL
    for outcome in ("unrunnable", "unanswered-after-fix"):
        held = _held()
        held["outcome"] = outcome
        held["detail"][policies.PERSON_ONLY_MARK] = True
        for policy in (_DIRECTS, None):
            fakes, ended = _through_hold(table, held, policy=policy)
            states = fakes.states()
            assert ended == "escalated", states
            assert states.count("fixing") == 1 and len(fakes.calls_for("fixing")) == 1, states
    # Unmarked, the same table still answers the hold direct itself (CASE 1).
    fakes, ended = _through_hold(table, _held())
    assert ended == "merged" and fakes.states().count("fixing") == 2, fakes.states()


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


@requires_postgres
def test_a_refusal_of_the_plain_retry_escalates_with_the_refused_answers(
    tmp_path: pathlib.Path,
) -> None:
    """sy-plain-retry-fresh-review CASE 4: the review of the fix's diff is refused, the decision
    resumes it with one plain brief, and that one is refused too: the item is escalated as a
    second refusal is today, never merging, and the person is offered the refused answers."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated" and "merged" not in path, path
        reviews = [b for b in w.ran if b["mode"] == "review"]
        assert [b.get("brief") for b in reviews] == [None, None, "plain"], reviews
        outcomes = [e["facts"].get("outcome") for e in w.timeline("ITEM-1")]
        assert outcomes.count("refused") == 2, outcomes
        body = w.api.ws("GET", "/items/ITEM-1", "viewer").body
        answers = list(load(BEFORE_AUTO).states["decision"].answers["refused"])
        assert body["question"] == {"cause": "refused", "answers": answers}, body

    asyncio.run(_run(tmp_path, "review-security-refuse-plain:refuse", check))


# sy-held-findings-by-id (lead, 2026-12-20): the item's open held findings are carried by ID,
# and a review's verdict answers each by ID. What a reviewer prints is read by the worker's own
# reader of a review answer (`sortyard.services.worker._verdict`, `_held_answers`), as the
# review Job's result line carries it, then bounded by the lane as `_observe` bounds it.


def _reviewed(answer: dict[str, Any], held: list[str]) -> dict[str, Any]:
    """The review result the worker reports for the reviewer's final `answer` line, given a
    brief holding `held`: as the lane reads it back (`outcome`, `detail`)."""
    from sortyard.services import worker as job

    verdict = job._verdict(json.dumps(answer), "a" * 40)
    said = job._held_answers(json.dumps(answer)) if held else None
    if said is not None:
        verdict = job._with_held_answers(verdict, *said)
    detail = {k: v for k, v in verdict.items() if k != "outcome"}
    return {"outcome": verdict["outcome"], "detail": detail}


def _by_id(
    answer: dict[str, Any], earlier: list[dict[str, Any]], dispatch: int = 9
) -> dict[str, Any]:
    from sortyard.lane.worker import fix_diff_bounded, held_brief, held_id, with_held_ids

    held = [e["id"] for e in held_brief(earlier)]
    known = [held_id(f, i) for i, f in enumerate(earlier)]
    stamped = with_held_ids(_reviewed(answer, held), dispatch, known)
    out = fix_diff_bounded(stamped, earlier, ["unanswered-after-fix"], f"H{dispatch}.")
    assert out is not None
    return dict(out)


APPROVE = {"verdict": "approve", "checked": ["the diff"], "evidence": ["git diff"]}


def test_case_1_a_verdict_omitting_a_held_id_leaves_it_open_and_security_goes_to_a_person() -> None:
    """CASE 1 (identity): the same commit reviewed again, its open findings carried by ID. An
    approval that answers the ordinary one by ID and leaves the security one out does not
    answer it: it stays open and goes to a person (unanswered-after-fix)."""
    earlier = [
        {"id": "H3.0", "key": "naming", "kind": "other", "text": "A name could be clearer."},
        {"id": "H3.1", "key": "leak", "kind": "security", "text": "The change logs a token."},
    ]
    out = _by_id({**APPROVE, "held-answers": {"H3.0": "renamed"}}, earlier)
    assert out["outcome"] == "unanswered-after-fix", out
    assert [f["id"] for f in out["detail"]["findings"]] == ["H3.1"]
    assert out["detail"]["fix_diff"]["answered"] == [0]
    assert out["detail"]["fix_diff"]["unanswered"] == [1]
    # Answered by ID, both: approved.
    both = _by_id({**APPROVE, "held-answers": {"H3.0": "renamed", "H3.1": "no log"}}, earlier)
    assert both["outcome"] == "approved", both
    # A report that re-raises nothing by ID and answers nothing: both stay open.
    raised = {"verdict": "findings", "findings": [{"key": "leak", "text": "t", "kind": "other"}]}
    kept = _by_id(raised, earlier)
    assert kept["outcome"] == "unanswered-after-fix", kept
    assert kept["detail"]["fix_diff"]["unanswered"] == [0, 1]


def test_case_2_two_security_reports_alike_after_redaction_are_two_held_findings() -> None:
    """CASE 2: two security reports whose texts are identical once redacted get two held IDs,
    and each must be answered by its own: answering one leaves the other open."""
    from sortyard.lane.worker import held_brief, with_held_ids
    from sortyard.redaction import masked

    one = "The log prints ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    two = "The log prints ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
    assert masked(one) == masked(two)
    first = _reviewed(
        {"verdict": "findings", "findings": [
            {"key": "token-log", "text": one, "kind": "security"},
            {"key": "token-log", "text": two, "kind": "security"},
        ]},
        [],
    )  # fmt: skip
    stamped = with_held_ids(first, 4)
    assert stamped is not None
    found = stamped["detail"]["findings"]
    assert [f["id"] for f in found] == ["H4.0", "H4.1"]
    briefed = held_brief(found, masked)
    assert [b["id"] for b in briefed] == ["H4.0", "H4.1"]
    assert all("key" not in b for b in briefed)  # IDs and redacted text, never keys
    assert [b["text"] for b in briefed] == [masked(one), masked(two)]
    half = _by_id({**APPROVE, "held-answers": {"H4.0": "removed"}}, found)
    assert half["outcome"] == "unanswered-after-fix", half
    assert [f["id"] for f in half["detail"]["findings"]] == ["H4.1"]
    whole = _by_id({**APPROVE, "held-answers": {"H4.0": "removed", "H4.1": "removed"}}, found)
    assert whole["outcome"] == "approved", whole


def test_case_3_a_non_blocking_held_finding_re_raised_by_id_as_security_blocks() -> None:
    """CASE 3: a carried non-blocking finding, re-raised by its ID as security, becomes
    blocking: never dropped as a duplicate, and the lane does not approve, even with an answer
    naming it."""
    earlier = [{"id": "H2.0", "key": "naming", "kind": "other", "text": "A name is unclear."}]
    again = {
        "verdict": "findings",
        "findings": [
            {"id": "H2.0", "key": "other", "text": "It leaks a token.", "kind": "security"}
        ],
        "held-answers": {"H2.0": "fixed"},
    }
    out = _by_id(again, earlier)
    assert out["outcome"] == "unanswered-after-fix", out
    (held,) = out["detail"]["findings"]
    assert held["id"] == "H2.0" and held["kind"] == "security"
    assert out["detail"]["fix_diff"]["unanswered"] == [0]


def test_case_4_a_verdict_naming_an_unknown_id_answers_nothing_and_is_unreadable() -> None:
    """CASE 4: a verdict naming an ID the item does not hold answers nothing (not even the
    held IDs it names correctly) and is recorded unreadable, for a person."""
    earlier = [{"id": "H5.0", "key": "naming", "kind": "other", "text": "A name is unclear."}]
    out = _by_id({**APPROVE, "held-answers": {"H5.0": "renamed", "H77.3": "fixed"}}, earlier)
    assert out["outcome"] != "approved", out
    assert out["detail"]["fix_diff"]["unreadable"] == 1  # counted, never by the name (R7)
    assert out["detail"]["fix_diff"]["answered"] == []
    assert out["detail"]["person_only"] is True
    assert [f["id"] for f in out["detail"]["findings"]] == ["H5.0"]


def test_case_3_a_contradictory_verdict_and_the_re_raise_report_reach_a_person() -> None:
    """CASE 3, R9: a verdict that answers a held ID and re-raises it is contradictory, a
    person's on any table (never an automatic direct); the re-raise's report (its text and
    anchor) is what the held finding now carries, the first report's beside it."""
    earlier = [{"id": "H2.0", "key": "naming", "kind": "other", "text": "A name is unclear."}]
    report = {"id": "H2.0", "key": "x", "text": "It leaks a token.", "kind": "security"}
    report["file"] = "src/a.py"
    both = {"verdict": "findings", "findings": [report], "held-answers": {"H2.0": "fixed"}}
    out = _by_id(both, earlier)
    assert out["detail"]["person_only"] is True and out["detail"]["cause"] == "result-unreadable"
    assert out["detail"]["fix_diff"]["contradictory"] == [0]
    plain = _by_id({"verdict": "findings", "findings": [report]}, earlier)
    assert plain["outcome"] == "unanswered-after-fix", plain
    (held,) = plain["detail"]["findings"]
    assert held["text"] == "It leaks a token." and held["file"] == "src/a.py"
    assert held["reports"] == [{"kind": "other", "text": "A name is unclear."}]
    assert [f["id"] for f in plain["detail"]["held_open"]] == ["H2.0"]


def test_case_4_an_unread_answer_or_a_claim_in_a_finding_is_unreadable() -> None:
    """CASE 4: an empty answer, a name that is no ID, or a finding naming an ID the item does
    not hold: nothing is dropped unseen, the verdict answers nothing and is a person's."""
    earlier = [{"id": "H5.0", "key": "naming", "kind": "other", "text": "A name is unclear."}]
    for said in ({"H5.0": "renamed", "H5.1": ""}, {"H5.0": "renamed", "not an id!": "x"}):
        out = _by_id({**APPROVE, "held-answers": said}, earlier)
        assert out["detail"]["person_only"] is True, out
        assert out["detail"]["fix_diff"]["answered"] == [], out
    claim = {"id": "H77.3", "key": "k", "text": "t", "kind": "other"}
    named = {"verdict": "findings", "findings": [claim], "held-answers": {"H5.0": "ok"}}
    out = _by_id(named, earlier)
    assert out["detail"]["fix_diff"]["unreadable"] == 1, out
    assert out["detail"]["person_only"] is True


def test_a_repeat_finding_never_replaces_an_unreadable_or_id_held_verdict() -> None:
    """R9: the redesign handoff matches held findings by ID: a distinct open security finding
    whose key looks like the repeated one is not covered, and an unreadable verdict stays one."""
    from sortyard.lane.worker import fix_diff_bounded, repeat_finding

    takes = ["approved", "findings", "repeat-finding", "unanswered-after-fix", "result-unreadable"]
    one = {"id": "H1.0", "key": "k", "kind": "security", "text": "first"}
    two = {"id": "H1.1", "key": "k", "kind": "security", "text": "second"}
    rounds = [{"findings": [one, two]}, {"findings": [one, two]}]
    reply = {"outcome": "findings", "detail": {"findings": [{**one}]}}
    bounded = fix_diff_bounded(reply, [one, two], takes)
    assert repeat_finding(reply, rounds, takes, bounded) is None  # H1.1 is open: a person's
    unknown = {
        "outcome": "findings",
        "detail": {"findings": [{**one}], "held_answers": {"H9.9": 1}},
    }
    bounded = fix_diff_bounded(unknown, [one], takes)
    assert bounded is not None and bounded["outcome"] == "result-unreadable"
    assert repeat_finding(unknown, rounds, takes, bounded) is None


def test_held_answers_survive_scope_and_packing() -> None:
    """A verdict whose new findings are all outside the scope keeps its held answers; an
    approval whose answers do not fit its message is unreadable, never a plain failure."""
    from sortyard.lane.worker import scoped
    from sortyard.services import worker as job

    reply = {
        "outcome": "findings",
        "detail": {
            "findings": [{"key": "k", "text": "t", "repository": "else/where", "file": "a"}],
            "held_answers": {"H1.0": True},
            "held_unread": 1,
        },
    }
    work = type("W", (), {"scope": None, "repository": "o/r"})()
    out = scoped(reply, work)
    assert out is not None and out["outcome"] == "approved", out
    assert out["detail"]["held_answers"] == {"H1.0": True} and out["detail"]["held_unread"] == 1
    many = {f"H{n}.{n}": True for n in range(400)}
    big = {"outcome": "approved", "head": "a" * 40, "held_answers": many}
    _, text = job._packed(big)
    assert json.loads(text)["outcome"] == "result-unreadable", text


def test_a_verify_round_names_two_findings_alike_apart() -> None:
    """Rule a: two recorded findings with the same key are two names in a verify brief, so one
    answer by name never fixes both."""
    from sortyard.lane.worker import distinct_names

    assert distinct_names(["leak", "leak", "x"]) == ["leak", "leak#2", "x"]


def test_an_approval_keeps_its_omitted_findings_open_by_id() -> None:
    """Rule b: an approval that leaves an ordinary held finding out of its answers merges, and
    the finding stays the item's open held finding by its ID (what a rebuilt head's review is
    handed next), also when the approval becomes a scope-growth hold."""
    from sortyard.lane.worker import growth_accepted

    earlier = [
        {"id": "H3.0", "key": "naming", "kind": "other", "text": "A name could be clearer."},
        {"id": "H3.1", "key": "docs", "kind": "other", "text": "A doc is stale."},
    ]
    out = _by_id({**APPROVE, "held-answers": {"H3.0": "renamed"}}, earlier)
    assert out["outcome"] == "approved", out
    assert [f["id"] for f in out["detail"]["held_open"]] == ["H3.1"]
    grown = [{"key": "growth", "text": "a new file", "kind": "scope-growth"}]
    held = growth_accepted(out, grown, None, ["unanswered-after-fix"])
    assert held is not None and held["outcome"] != "approved", held
    assert "H3.1" in [f.get("id") for f in held["detail"]["held_open"]]


def test_every_blocking_re_raise_keeps_its_report() -> None:
    """Rule c: a re-raise of a held finding that is blocking already still carries its own
    report (text and anchor) to the person, the earlier reports beside it, never dropped."""
    earlier = [{"id": "H2.0", "key": "leak", "kind": "security", "text": "A token is logged."}]
    report = {"id": "H2.0", "key": "leak", "kind": "security", "text": "Still logged in b.py."}
    report["file"] = "src/b.py"
    out = _by_id({"verdict": "findings", "findings": [report]}, earlier)
    assert out["outcome"] == "unanswered-after-fix", out
    (held,) = out["detail"]["findings"]
    assert held["text"] == "Still logged in b.py." and held["file"] == "src/b.py"
    assert held["reports"] == [{"kind": "security", "text": "A token is logged."}]


def test_a_verify_brief_names_recorded_findings_by_held_id_and_reports_stay_apart() -> None:
    """Rules a, b, d on a pinned verify round: the brief names each recorded finding by its
    held ID (never its key), a `fixed` answer by key answers nothing, and a new blocking report
    alike by key to a recorded one is a finding of its own, never merged into it."""
    from sortyard.kernel.item import _verified
    from sortyard.services import worker as job

    recorded = [
        {"key": "leak", "kind": "security", "text": "a"},
        {"key": "leak", "kind": "security", "text": "b"},
    ]
    names = ["H0.0", "H0.1"]
    by_key = {"verdict": "verify", "fixed": {"leak": True}, "new": [], "evidence": ["x"]}
    said = job._verified(by_key, "a" * 40, names)
    assert said["fixed"] == "00" and said["outcome"] == "findings"
    one = {"verdict": "verify", "fixed": {"H0.0": True}, "new": [], "evidence": ["x"]}
    (outcome, detail), _ = _verified(list(recorded), job._verified(one, "a" * 40, names))
    assert outcome == "findings" and [f["text"] for f in detail["findings"]] == ["b"]
    alike = {"key": "leak", "kind": "security", "text": "c"}
    both = {"head": "a" * 40, "fixed": "11", "new": [alike]}
    (outcome, detail), _ = _verified(list(recorded), both)
    assert outcome == "findings" and [f["text"] for f in detail["findings"]] == ["c"]


def test_held_findings_and_answers_are_withheld_from_the_runs_api() -> None:
    """R7: an item's open held findings and a review's answers by the IDs it named are
    reviewer text, served only as the blocking kind, never their keys, prose or anchors."""
    from sortyard.api.handlers import redacted

    detail = {
        "held_open": [
            {"id": "H1.0", "key": "leak", "kind": "security", "text": "secret prose"},
            {"id": "H1.1", "key": "nm", "kind": "other", "text": "more prose", "file": "x.py"},
        ],
        "held_answers": {"reviewer-words": True},
        "fix_diff": {"unreadable": 1},
    }
    shown = json.dumps(redacted(detail))
    for said in ("leak", "secret prose", "more prose", "x.py", "reviewer-words", "nm"):
        assert said not in shown, shown


def test_held_answers_that_do_not_fit_still_name_the_whole_result_by_digest() -> None:
    """R9: a findings report whose answers to held findings do not fit the message names its
    whole result (findings and answers) by digest, which main prints to the kept log."""
    from sortyard.services import worker as job

    many = {f"H{n}.{n}": True for n in range(400)}
    finding = {"key": "leak", "text": "t", "kind": "security"}
    big = {"outcome": "findings", "head": "a" * 40, "finding": "leak", "findings": [finding]}
    result, text = job._packed({**big, "held_answers": many})
    assert isinstance(result, job.Whole), text
    assert result.whole["held_answers"] == many and result.whole["findings"] == [finding]
    assert json.loads(text)["full"]["sha256"] == job.full_digest(result.whole)
    approved = {"outcome": "approved", "head": "a" * 40, "held_answers": many}
    result, text = job._packed(approved)
    assert isinstance(result, job.Whole) and result.whole["held_answers"] == many
    assert json.loads(text)["outcome"] == "result-unreadable"
    assert json.loads(text)["full"]["sha256"] == job.full_digest(result.whole)


# sy-held-findings-by-id, the five held findings of 2026-12-20's direction, each with its test.


@requires_postgres
def test_the_open_set_is_the_whole_held_record_kept_by_an_unreadable_hold_and_a_scope_accept() -> (
    None
):
    """blocking-reraise-loses-its-report and omitted-findings-disappear-from-open-set: the item's
    open held findings, as the next review is handed them (`Items.last_findings`), are the whole
    held record (ID, key, kind, text, anchor, report history), also when a result-unreadable hold
    recorded them (a blocking upgrade on a contradictory verdict); and a person's acceptance of
    scope growth answers the growth alone, never the other held IDs."""
    import functools

    import psycopg
    import psycopg.conninfo
    from psycopg.types.json import Jsonb

    from sortyard.kernel.ledger import Ledger
    from sortyard.kernel.store import Items
    from tests.api_harness import INSTALLATION, WS
    from tests.pg import migrated_database
    from tests.test_ledger_projection import transition

    upgraded = {
        "id": "H2.0",
        "key": "leak",
        "kind": "security",
        "text": "Still logged in b.py.",
        "file": "src/b.py",
        "repository": "o/r",
        "reports": [{"kind": "other", "text": "A token may be logged."}],
    }
    ordinary = {"id": "H2.1", "key": "naming", "kind": "other", "text": "A name is unclear."}
    growth = {"key": "scope-growth:g1", "kind": "other", "text": "The fix added a file."}
    for db in migrated_database():
        opener = functools.partial(psycopg.connect, psycopg.conninfo.make_conninfo(dbname=db.name))
        with opener(autocommit=True) as conn:
            conn.execute(
                "INSERT INTO sortyard.installation (doc) VALUES (%s)", [Jsonb(INSTALLATION)]
            )
            doc = {"id": WS, "installation_id": INSTALLATION["id"], "name": WS}
            conn.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(doc)])
        books, items = Ledger(opener), Items(opener)
        books.create_item(tenant=WS, item="ITEM-1", project="p", title="t")
        books.record(transition(1, "reviewing"))
        books.record(
            transition(
                2,
                "escalated",
                from_state="reviewing",
                from_kind="work",
                cause="outcome",
                outcome="result-unreadable",
                detail={"cause": "result-unreadable", "held_open": [upgraded, ordinary]},
            )
        )
        found = items.last_findings(WS, "ITEM-1")
        assert found == [upgraded, ordinary], found
        # An unreadable verify round's mark (`blocking`, held_for_person) is kept with the record.
        books.record(transition(3, "reviewing", from_state="escalated", cause="decision"))
        marked = [{**upgraded, "blocking": True}, {**ordinary, "blocking": True}]
        books.record(
            transition(
                4, "escalated", from_state="reviewing", from_kind="work", cause="outcome",
                outcome="result-unreadable",
                detail={"cause": "result-unreadable", "held_open": marked},
            )
        )  # fmt: skip
        assert items.last_findings(WS, "ITEM-1") == marked
        books.record(transition(5, "reviewing", from_state="escalated", cause="decision"))
        books.record(
            transition(
                6,
                "decision",
                from_state="reviewing",
                from_kind="work",
                cause="outcome",
                outcome="unanswered-after-fix",
                detail={
                    "rule": "scope-growth",
                    "findings": [growth],
                    "held_open": [ordinary, growth],
                },
            )
        )
        assert [f["id"] for f in items.last_findings(WS, "ITEM-1")] == ["H2.1", "H6.1"]
        books.record(
            transition(
                7,
                "fixing",
                from_state="decision",
                cause="decision",
                detail={"scope_accepted": True},
            )
        )
        # The acceptance answered the growth alone: the ordinary held finding stays open.
        assert items.last_findings(WS, "ITEM-1") == [ordinary]


def test_verify_round_an_unknown_id_beside_a_valid_answer_answers_nothing_for_a_person() -> None:
    """verify-round-still-answers-by-key (Case 4): a pinned verify round's verdict that answers
    its held security finding by ID and also names an ID the round does not hold is never an
    approval: the worker hands every name it gave to the lane, and the lane's held-ID check
    records the whole verdict unreadable, a person's. A non-boolean answer is unread alike."""
    from sortyard.lane.worker import outcome_of, verify_bounded
    from sortyard.services import worker as job

    recorded = [{"id": "H3.0", "key": "leak", "kind": "security", "text": "A token is logged."}]
    stay = {
        "tenant": "t",
        "item": "ITEM-1",
        "dispatch": 4,
        "state": "reviewing",
        "detail": {"head": HELD, "recorded": recorded, "outcomes": ["approved", "findings",
                   "result-unreadable"]},
    }  # fmt: skip
    for fixed in ({"H3.0": True, "H9.9": True}, {"H3.0": True, "leak": True}, {"H3.0": "yes"}):
        answer = {"verdict": "verify", "fixed": fixed, "new": [], "evidence": ["git diff"]}
        result = job._verified(answer, HELD, ["H3.0"])
        assert result["outcome"] == "findings", result  # the worker never approves it
        read = outcome_of("reviewing", json.dumps(result), 0.0, stay["detail"])
        assert read is not None, result
        out = verify_bounded(read, stay)
        assert out is not None and out["outcome"] == "result-unreadable", out
        assert out["detail"]["person_only"] is True
        assert [f["id"] for f in out["detail"]["held_open"]] == ["H3.0"]
    # Only the held ID, answered: the verdict stands as the worker gave it.
    answer = {"verdict": "verify", "fixed": {"H3.0": True}, "new": [], "evidence": ["git diff"]}
    result = job._verified(answer, HELD, ["H3.0"])
    read = outcome_of("reviewing", json.dumps(result), 0.0, stay["detail"])
    assert read is not None and verify_bounded(read, stay) == read


@pytest.mark.parametrize(
    "takes",
    [
        ["approved", "findings", "repeat-finding", "unrunnable"],  # a design table
        ["approved", "findings", "repeat-finding", "unanswered-after-fix", "result-unreadable"],
    ],
)
def test_a_repeat_finding_never_replaces_a_person_only_result(takes: list[str]) -> None:
    """key-based-repeat-overrides-held-verdict: a blocking re-raise by its held ID, sent to two
    fixes already, held person-only (unrunnable on a table without unanswered-after-fix) stays a
    person's: repeat-finding never replaces a person-only result, on any table."""
    from sortyard.lane.worker import fix_diff_bounded, repeat_finding

    one = {"id": "H1.0", "key": "naming", "kind": "other", "text": "a name"}
    rounds = [{"findings": [one]}, {"findings": [one]}]
    report = {"id": "H1.0", "key": "naming", "kind": "security", "text": "it leaks"}
    reply = {"outcome": "findings", "detail": {"findings": [report]}}
    bounded = fix_diff_bounded(reply, [one], takes)
    assert bounded is not None
    if "unanswered-after-fix" not in takes:
        assert bounded["outcome"] == "unrunnable" and bounded["detail"]["person_only"] is True
    marked = {**bounded, "detail": {**bounded["detail"], "person_only": True}}
    assert repeat_finding(reply, rounds, takes, marked) is None


def test_an_approval_too_big_for_its_message_is_read_back_whole_with_its_held_answers() -> None:
    """held-answers-missing-from-whole-result: an approval whose answers to the held findings do
    not fit the termination message is read back whole from the kept log by its digest, as a
    findings result is, and its held answers reach the verdict's judging by ID."""
    from sortyard.lane.jobs import RESULT_CONTAINER
    from sortyard.lane.worker import Launcher, fix_diff_bounded, unreadable_result
    from sortyard.services import worker as job

    earlier = [
        {"id": f"H{n}.{n}", "key": f"k{n}", "kind": "other", "text": "t"} for n in range(400)
    ]
    many = {f["id"]: True for f in earlier}
    approved = {"outcome": "approved", "head": HELD, "checked": ["the diff"], "held_answers": many}
    result, text = job._packed(approved)
    assert isinstance(result, job.Whole) and json.loads(text)["outcome"] == "result-unreadable"
    log = [(RESULT_CONTAINER, job.FULL_MARKER + job.full_line(result.whole))]
    stay = {"tenant": "t", "item": "ITEM-1", "dispatch": 1, "state": "reviewing",
            "detail": {"outcomes": ["approved", "findings", "result-unreadable"]}}  # fmt: skip
    stop = unreadable_result("reviewing", text, stay, "job")
    assert stop is not None
    got = Launcher._whole(_KeptLog(log), stay, "job", text, stop)  # type: ignore[arg-type]
    assert got["outcome"] == "approved" and got["detail"]["whole"] == "digest", got
    assert got["detail"]["held_answers"] == many
    judged = fix_diff_bounded(got, earlier, ["unanswered-after-fix"], "H1.")
    assert judged is not None and judged["outcome"] == "approved", judged
    assert judged["detail"]["fix_diff"]["answered"] == list(range(400))
    # A log line that does not match the digest is still a person's.
    altered = [(RESULT_CONTAINER, job.FULL_MARKER + job.full_line({**result.whole, "x": 1}))]
    gone = Launcher._whole(_KeptLog(altered), stay, "job", text, stop)  # type: ignore[arg-type]
    assert gone["outcome"] == "result-unreadable", gone


# sy-held-findings-by-id, the two held findings of the 2026-12-20 directed round, each tested.

_VERIFY_STAY: dict[str, Any] = {
    "tenant": "t",
    "item": "ITEM-1",
    "dispatch": 4,
    "state": "reviewing",
    "detail": {
        "head": HELD,
        "recorded": [{"id": "H3.0", "key": "leak", "kind": "security", "text": "A token."}],
        "outcomes": ["approved", "findings", "result-unreadable"],
    },
}


def test_a_verify_result_without_the_held_id_check_is_a_persons_never_positional_bits() -> None:
    """verify-round-still-answers-by-key (0): an item with held IDs is answered only by a verify
    verdict the worker checked by ID. The old image's shape, positional bits with no held-ID
    metadata (its unknown names already dropped), is unreadable, a person's: never an approval
    that closes the held security finding. The current worker always says it checked."""
    from sortyard.lane.worker import outcome_of, verify_bounded
    from sortyard.services import worker as job

    old = {"outcome": "approved", "head": HELD, "fixed": "1", "new": [], "noticed_dropped": 0}
    read = outcome_of("reviewing", json.dumps(old), 0.0, _VERIFY_STAY["detail"])
    assert read is not None and read["outcome"] == "approved", read
    out = verify_bounded(read, _VERIFY_STAY)
    assert out is not None and out["outcome"] == "result-unreadable", out
    assert out["detail"]["person_only"] is True
    assert out["detail"]["fix_diff"]["unchecked"] is True
    assert [f["id"] for f in out["detail"]["held_open"]] == ["H3.0"]
    # The current worker's approval of the same held ID says it checked, and stands.
    answer = {"verdict": "verify", "fixed": {"H3.0": True}, "new": [], "evidence": ["git diff"]}
    result = job._verified(answer, HELD, ["H3.0"])
    assert result["outcome"] == "approved", result
    assert result["held_checked"] == job.held_digest(["H3.0"]), result
    read = outcome_of("reviewing", json.dumps(result), 0.0, _VERIFY_STAY["detail"])
    assert read is not None and verify_bounded(read, _VERIFY_STAY) == read


def test_an_unknown_id_in_a_verify_rounds_new_report_answers_nothing_for_a_person() -> None:
    """verify-round-still-answers-by-key (0), Case 4: the IDs a verify verdict's new reports
    name are checked as its answers are. A report naming an ID the round does not hold, or one
    that is no ID, leaves the whole verdict unreadable, its valid answer included; a report
    naming the round's own held ID is a re-raise and passes the check."""
    from sortyard.lane.worker import outcome_of, verify_bounded
    from sortyard.services import worker as job

    for claim in ("H9.9", "not an id!"):
        report = {"key": "other", "kind": "other", "text": "A name.", "id": claim}
        answer = {
            "verdict": "verify", "fixed": {"H3.0": True}, "new": [report], "evidence": ["diff"]
        }  # fmt: skip
        result = job._verified(answer, HELD, ["H3.0"])
        assert result["outcome"] == "findings", result
        read = outcome_of("reviewing", json.dumps(result), 0.0, _VERIFY_STAY["detail"])
        assert read is not None, result
        out = verify_bounded(read, _VERIFY_STAY)
        assert out is not None and out["outcome"] == "result-unreadable", (claim, out)
        assert out["detail"]["person_only"] is True
    # The lane checks the claims itself too: a report naming an unknown ID with no worker count.
    read = {
        "outcome": "findings",
        "detail": {"head": HELD, "fixed": "1", "held_checked": job.held_digest(["H3.0"]),
                   "new": [{"key": "x", "text": "t", "id": "H9.9"}]},
    }  # fmt: skip
    out = verify_bounded(read, _VERIFY_STAY)
    assert out is not None and out["outcome"] == "result-unreadable", out
    report = {"key": "leak", "kind": "security", "text": "Still logged.", "id": "H3.0"}
    answer = {"verdict": "verify", "fixed": {"H3.0": False}, "new": [report], "evidence": ["d"]}
    result = job._verified(answer, HELD, ["H3.0"])
    assert "held_unknown" not in result and "held_unread" not in result, result
    read = outcome_of("reviewing", json.dumps(result), 0.0, _VERIFY_STAY["detail"])
    assert read is not None and verify_bounded(read, _VERIFY_STAY) == read


def test_an_unreadable_verify_verdict_carries_the_held_set_unchanged_and_blocking() -> None:
    """blocking-reraise-loses-its-report (person's direction, 2026-12-21): an unreadable verify
    verdict never rebuilds held_open from what it says. The round's held findings are carried
    as they were held, each kind kept and each marked blocking for the person, and the result
    names the kept log of the Job by the report's digest."""
    from sortyard.lane.worker import blocks, verify_bounded

    stay = {
        **_VERIFY_STAY,
        "detail": {
            **_VERIFY_STAY["detail"],
            "recorded": [
                {"id": "H3.0", "key": "leak", "kind": "security", "text": "A token."},
                {"id": "H3.1", "key": "name", "kind": "other", "text": "A name."},
            ],
        },
    }
    again = {"id": "H3.1", "key": "name", "kind": "data-loss", "text": "Rows lost.",
             "file": "src/a.py", "repository": "o/r"}  # fmt: skip
    new = {"key": "fresh", "kind": "security", "text": "Another leak.", "file": "src/b.py"}
    read = {
        "outcome": "findings",
        "detail": {"head": HELD, "fixed": "00", "held_checked": "x", "held_unknown": 1,
                   "held_named": ["H9.9"], "new": [again, new]},
    }  # fmt: skip
    log = {"job": "sy-job", "dispatch": 4, "sha256": "ab" * 32}
    out = verify_bounded(read, stay, log)
    assert out is not None and out["outcome"] == "result-unreadable", out
    assert out["detail"]["person_only"] is True
    held = out["detail"]["held_open"]
    assert [(f["id"], f["kind"], f["text"]) for f in held] == [
        ("H3.0", "security", "A token."),
        ("H3.1", "other", "A name."),
    ], held
    assert all(blocks(f) for f in held) and out["detail"]["findings"] == held
    assert out["detail"]["log"] == log and "ab" * 32 in out["detail"]["reason"]
    # The next review: an approval that leaves the ordinary, blocking-marked finding unanswered
    # holds for a person, never merges (treated as at least data-loss).
    from sortyard.lane.worker import fix_diff_bounded

    takes = ["approved", "findings", "unanswered-after-fix", "result-unreadable"]
    approval = {"outcome": "approved", "detail": {"head": HELD, "held_answers": {"H3.0": "fixed"}}}
    after = fix_diff_bounded(approval, held, takes, "H5.")
    assert after is not None and after["outcome"] != "approved", after


def test_a_repeat_finding_keeps_the_whole_held_report_for_its_designer() -> None:
    """blocking-reraise-loses-its-report (3): on the redesign route a blocking re-raise keeps
    its whole bounded report: each finding's anchor, and the item's open held findings with
    their report history (`held_open`), which the designer's brief carries, redacted."""
    from sortyard.lane.worker import fix_diff_bounded, repeat_finding

    one = {"id": "H1.0", "key": "leak", "kind": "security", "text": "A token is logged."}
    rounds = [{"findings": [one]}, {"findings": [one]}]
    report = {"id": "H1.0", "key": "leak", "kind": "security", "text": "Still logged.",
              "file": "src/a.py", "repository": "o/r", "rule": "R1"}  # fmt: skip
    reply = {"outcome": "findings", "detail": {"head": HELD, "findings": [report]}}
    takes = ["approved", "findings", "repeat-finding", "unanswered-after-fix"]
    bounded = fix_diff_bounded(reply, [one], takes, "H5.")
    assert bounded is not None and bounded["outcome"] == "unanswered-after-fix", bounded
    again = repeat_finding(reply, rounds, takes, bounded, None, "H5.")
    assert again is not None and again["outcome"] == "repeat-finding", again
    found = again["detail"]["findings"][0]
    assert (found["file"], found["repository"], found["rule"]) == ("src/a.py", "o/r", "R1")
    held = again["detail"]["held_open"]
    assert held[0]["id"] == "H1.0" and held[0]["file"] == "src/a.py", held
    assert held[0]["reports"] == [{"kind": "security"}]  # no mask given: the text withheld
    masked = repeat_finding(reply, rounds, takes, bounded, lambda v: v, "H5.")
    assert masked is not None and masked["detail"]["held_open"] == bounded["detail"]["held_open"]
    assert masked["detail"]["held_open"][0]["reports"] == [
        {"kind": "security", "text": "A token is logged."}
    ]
    assert again["detail"]["fix_diff"] == bounded["detail"]["fix_diff"]


@requires_postgres
def test_last_findings_reads_a_repeat_finding_as_it_reads_other_outcomes() -> None:
    """blocking-reraise-loses-its-report (3): after a repeat-finding the item's open held
    findings are that outcome's (`held_open`, whole), never the older report's; a repeat-finding
    recorded before it kept `held_open` is read by its findings, as other outcomes are."""
    import functools

    import psycopg
    import psycopg.conninfo
    from psycopg.types.json import Jsonb

    from sortyard.kernel.ledger import Ledger
    from sortyard.kernel.store import Items
    from tests.api_harness import INSTALLATION, WS
    from tests.pg import migrated_database
    from tests.test_ledger_projection import transition

    older = {"id": "H1.0", "key": "leak", "kind": "other", "text": "A token may be logged."}
    whole = {
        "id": "H1.0", "key": "leak", "kind": "security", "text": "Still logged.",
        "file": "src/a.py", "repository": "o/r",
        "reports": [{"kind": "other", "text": "A token may be logged."}],
    }  # fmt: skip
    for db in migrated_database():
        opener = functools.partial(psycopg.connect, psycopg.conninfo.make_conninfo(dbname=db.name))
        with opener(autocommit=True) as conn:
            conn.execute(
                "INSERT INTO sortyard.installation (doc) VALUES (%s)", [Jsonb(INSTALLATION)]
            )
            doc = {"id": WS, "installation_id": INSTALLATION["id"], "name": WS}
            conn.execute("INSERT INTO sortyard.workspace (doc) VALUES (%s)", [Jsonb(doc)])
        books, items = Ledger(opener), Items(opener)
        books.create_item(tenant=WS, item="ITEM-1", project="p", title="t")
        books.record(transition(1, "reviewing"))
        books.record(
            transition(
                2, "fixing", from_state="reviewing", from_kind="work", cause="outcome",
                outcome="findings", detail={"findings": [older]},
            )
        )  # fmt: skip
        books.record(transition(3, "reviewing", from_state="fixing", cause="outcome"))
        books.record(
            transition(
                4, "decision", from_state="reviewing", from_kind="work", cause="outcome",
                outcome="repeat-finding",
                detail={"rule": "repeat-finding", "findings": [{**whole, "repeated": True}],
                        "held_open": [whole]},
            )
        )  # fmt: skip
        assert items.last_findings(WS, "ITEM-1") == [whole]
        books.record(transition(5, "reviewing", from_state="decision", cause="outcome"))
        new = {"id": "H6.0", "key": "leak2", "kind": "security", "text": "Logged.",
               "file": "src/b.py", "repeated": True}  # fmt: skip
        books.record(
            transition(
                6, "decision", from_state="reviewing", from_kind="work", cause="outcome",
                outcome="repeat-finding", detail={"rule": "repeat-finding", "findings": [new]},
            )
        )  # fmt: skip
        found = items.last_findings(WS, "ITEM-1")
        assert found == [{k: v for k, v in new.items() if k != "repeated"}], found


# sy-held-findings-by-id, the last directed round (2026-12-20): the reviewer's two reproductions.


def test_a_verify_result_not_bound_to_the_pinned_held_ids_goes_to_a_person() -> None:
    """verify-round-still-answers-by-key: a verify result is accepted only when it answers by
    the exact held IDs pinned on the stay. The key-based approval fixture of a legacy brief,
    run through the current worker against a stay pinned to other held IDs, an older worker's
    count or positional bits, and an answer that leaves a held ID out or names another, each
    end at a person (result-unreadable, person-only), the held security finding still open:
    nothing approved, nothing closed."""
    from sortyard.lane.worker import outcome_of, verify_bounded
    from sortyard.services import worker as job

    def judged(message: dict[str, Any]) -> dict[str, Any]:
        read = outcome_of("reviewing", json.dumps(message), 0.0, _VERIFY_STAY["detail"])
        assert read is not None, message
        out = verify_bounded(read, _VERIFY_STAY)
        assert out is not None
        return dict(out)

    # The legacy brief's keys (`recorded: ["k1"]`), answered by key, through the current worker.
    legacy = job._verdict(
        json.dumps({"verdict": "verify", "fixed": {"k1": True}, "new": [], "evidence": ["d"]}),
        HELD,
        ["k1"],
    )
    assert legacy["outcome"] == "approved", legacy  # the worker alone cannot tell
    shapes = [
        legacy,
        {**legacy, "held_checked": 1},  # a count with no IDs
        {k: v for k, v in legacy.items() if k != "held_checked"},  # an older image's bits
        # the current worker, the round's ID left out, or another one named
        job._verified(
            {"verdict": "verify", "fixed": {}, "new": [], "evidence": ["d"]}, HELD, ["H3.0"]
        ),
        job._verified(
            {
                "verdict": "verify",
                "fixed": {"H3.0": True, "H9.9": True},
                "new": [],
                "evidence": ["d"],
            },
            HELD,
            ["H3.0"],
        ),
        # the right IDs' digest, but not one bit per held ID
        {**legacy, "fixed": "11", "held_checked": job.held_digest(["H3.0"])},
    ]
    for shape in shapes:
        out = judged(shape)
        assert out["outcome"] == "result-unreadable", (shape, out)
        assert out["detail"]["person_only"] is True
        assert [f["id"] for f in out["detail"]["held_open"]] == ["H3.0"]
        assert out["detail"]["findings"][0]["kind"] == "security"
    # Bound to the pinned ID, the same approval stands.
    bound = job._verified(
        {"verdict": "verify", "fixed": {"H3.0": True}, "new": [], "evidence": ["d"]}, HELD, ["H3.0"]
    )
    out = judged(bound)
    assert out["outcome"] == "approved", out


def test_an_overflowing_verify_report_with_a_data_loss_re_raise_goes_to_a_person_whole() -> None:
    """blocking-reraise-loses-its-report: a verify report that does not fit the termination
    message whole is never cut or counted: the worker sends result-unreadable naming the whole
    report's digest, kept in the log with the data-loss re-raise, its kind and its file; the
    lane puts it to a person and never reads it back or rebuilds held_open from part of it. A
    partial report from any worker is a person's too, and rebuilds nothing."""
    from sortyard.lane.jobs import RESULT_CONTAINER
    from sortyard.lane.worker import Launcher, verify_bounded
    from sortyard.services import worker as job

    stay = {
        **_VERIFY_STAY,
        "detail": {
            **_VERIFY_STAY["detail"],
            "recorded": [
                {"id": "H3.0", "key": "leak", "kind": "security", "text": "A token."},
                {"id": "H3.1", "key": "name", "kind": "other", "text": "A name."},
            ],
        },
    }
    again = {"id": "H3.1", "key": "name", "kind": "data-loss", "text": "Rows lost.",
             "file": "src/a.py", "repository": "o/r"}  # fmt: skip
    noise = [{"key": f"n{n}", "kind": "other", "text": "x" * 400} for n in range(40)]
    answer = {"verdict": "verify", "fixed": {"H3.0": True, "H3.1": False},
              "new": [*noise, again], "evidence": ["d"]}  # fmt: skip
    result = job._verdict(json.dumps(answer), HELD, ["H3.0", "H3.1"])
    final, text = job._packed(result)
    sent = json.loads(text)
    assert sent["outcome"] == "result-unreadable", sent
    assert isinstance(final, job.Whole)
    kept = [f for f in final.whole["new"] if f.get("id") == "H3.1"]
    assert kept == [{"key": "name", "text": "Rows lost.", "kind": "data-loss",
                     "repository": "o/r", "file": "src/a.py", "id": "H3.1"}]  # fmt: skip
    assert len(final.whole["new"]) == 41 and final.whole["fixed"] == "10"
    # The lane: a person's, even with the whole report readable in the log by its digest.
    from sortyard.lane.worker import unreadable_result

    stop = unreadable_result("reviewing", text, stay, "job")
    assert stop is not None and stop["outcome"] == "result-unreadable"
    log = [(RESULT_CONTAINER, job.FULL_MARKER + job.full_line(final.whole))]
    got = Launcher._whole(_KeptLog(log), stay, "job", text, stop)  # type: ignore[arg-type]
    assert got["outcome"] == "result-unreadable" and got["detail"]["person_only"] is True, got
    assert "approved" not in json.dumps(got["detail"])
    # A partial report (an older worker's overflow count) rebuilds no held_open from its part.
    partial = {
        "outcome": "findings",
        "detail": {"head": HELD, "fixed": "10", "held_checked": job.held_digest(["H3.0", "H3.1"]),
                   "dropped": 1, "new": [{"key": "more-blocking-findings", "kind": "security",
                                          "text": "1 more security findings did not fit"}]},
    }  # fmt: skip
    out = verify_bounded(partial, stay)
    assert out is not None and out["outcome"] == "result-unreadable", out
    assert out["detail"]["person_only"] is True and out["detail"]["fix_diff"]["partial"] is True
    assert [f.get("id") for f in out["detail"]["held_open"]] == ["H3.0", "H3.1"]
    assert out["detail"]["held_open"][1]["kind"] == "other"  # the held record, not a guess


def test_an_oversized_verify_result_with_a_data_loss_re_raise_goes_to_a_person_all_blocking() -> (
    None
):
    """blocking-reraise-loses-its-report (person's direction, 2026-12-21), through the launcher:
    a verify Job whose report does not fit the termination message (its whole report, with a
    data-loss re-raise of an ordinary held finding, in the kept log by its digest) ends at a
    person, result-unreadable and person-only; every held finding of the item is carried
    unchanged and blocking, never rebuilt from the log; and the result links the kept log by
    the digest the message names. A result too big even for its digest goes the same way."""
    from sortyard.lane.jobs import RESULT_CONTAINER
    from sortyard.lane.worker import blocks, job_name
    from sortyard.services import worker as job
    from tests.test_lane_worker import HEAD, TENANT, call, world

    recorded = [
        {"id": "H3.0", "key": "leak", "kind": "security", "text": "A token."},
        {"id": "H3.1", "key": "name", "kind": "other", "text": "A name."},
    ]
    again = {"id": "H3.1", "key": "name", "kind": "data-loss", "text": "Rows lost.",
             "file": "src/a.py", "repository": "o/r"}  # fmt: skip
    noise = [{"key": f"n{n}", "kind": "other", "text": "x" * 400} for n in range(40)]
    answer = {"verdict": "verify", "fixed": {"H3.0": True, "H3.1": False},
              "new": [*noise, again], "evidence": ["d"]}  # fmt: skip
    final, text = job._packed(job._verdict(json.dumps(answer), HEAD, ["H3.0", "H3.1"]))
    sent = json.loads(text)
    assert sent["outcome"] == "result-unreadable" and isinstance(final, job.Whole), sent
    digest = sent["full"]["sha256"]
    log = [(RESULT_CONTAINER, job.FULL_MARKER + job.full_line(final.whole))]
    for message in (text, json.dumps({k: v for k, v in sent.items() if k != "full"})):
        with world() as w:
            launcher = w.launcher()
            launcher._full_log = lambda *_: log
            detail = {"head": HEAD, "recorded": recorded,
                      "outcomes": ["approved", "findings", "result-unreadable"]}  # fmt: skip
            stay = call("ITEM-1", "reviewing", 4, detail=detail)
            launcher.launch(stay)
            name = job_name(TENANT, "ITEM-1", 4)
            w.cluster.finish(name, message)
            said = launcher.observe(stay)
        assert said is not None and said["outcome"] == "result-unreadable", said
        got = said["detail"]
        assert got["person_only"] is True and got["cause"] == "result-unreadable", got
        held = got["held_open"]
        assert [(f["id"], f["kind"], f["text"]) for f in held] == [
            ("H3.0", "security", "A token."),
            ("H3.1", "other", "A name."),
        ], held
        assert all(blocks(f) for f in held) and got["findings"] == held
        want = digest if "full" in json.loads(message) else None
        assert got["log"]["job"] == name and got["log"]["dispatch"] == 4
        if want is not None:
            assert got["log"]["sha256"] == want and want in got["reason"]
        assert "approved" not in json.dumps(got)
