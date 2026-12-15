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
from datetime import UTC, datetime
from typing import Any

from sortyard.report import exit_report
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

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
    from sortyard.kernel.states import shipped_text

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
            # The review of the directed fix is under the post-fix hold (sy-hiccups-recheck-asks):
            # a full review handed the held finding by its reference (R7: as the item's redacted
            # findings path serves it, never the reviewer's words), not the first review's.
            third = reviews(w)[2]["text"]
            assert "reviewed under that hold" in third and '"ref": "held-' in third, third
            assert '"key": "keep-me"' not in third and "logs a token" not in third, third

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


# sy-hiccups-recheck-asks, CASES 7 and 8: a person's recheck of a review the fix-diff rule held.
HOLD_REVIEW = "review-introduce-security-until-secured"


def _lead_pushes(w: World, branch: str, name: str) -> str:
    """The lead pushes a commit of their own to the item's branch, as a person would."""
    from tests.worker_harness import git

    work = w.root / "lead"
    if not work.exists():
        git("clone", "--quiet", w.bare.as_uri(), str(work), cwd=w.root)
    git("fetch", "--quiet", "origin", cwd=work)
    git("checkout", "--quiet", "-B", branch, f"origin/{branch}", cwd=work)
    (work / name).write_text("the lead's own repair\n")
    git("add", name, cwd=work)
    git("commit", "--quiet", "-m", f"lead: {name}", cwd=work)
    git("push", "--quiet", "origin", branch, cwd=work)
    head = git("rev-parse", "HEAD", cwd=work).strip()
    w.fake.push(w.repo, branch, sha=head)
    return head


async def _held(w: World, service: Service) -> None:
    """The item's one fix introduced a security problem: its fix-diff review held it, and the
    item is with a person, its question unanswered-after-fix."""
    admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
    assert admitted.status == 201, admitted.body
    await drive(w, service, lambda: w.path("ITEM-1")[-1:] == ["escalated"], "the held review")
    path = w.path("ITEM-1")
    assert path.count("fixing") == 1 and "merged" not in path, path
    item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
    assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]
    assert "recheck" in item["question"]["answers"], item["question"]


def _after_the_hold(w: World) -> list[str]:
    """The states the item entered after the held review's escalation; the queue the person's
    stay sends work through (it gave the slot back) left out."""
    path = w.path("ITEM-1")
    at = path.index("escalated")
    while path[at + 1 : at + 2] == ["escalated"]:  # the transition and its escalation Event
        at += 1
    return [s for s in path[at + 1 :] if s != "admitted"]


def _recheck(w: World) -> None:
    sent = {"answer": "recheck", "reason": "I pushed a fix for the token in the log."}
    reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
    assert reply.status == 202, reply.body  # no 422: recheck fits unanswered-after-fix


@requires_postgres
def test_a_recheck_of_a_held_review_with_a_new_head_reviews_that_head_before_the_merge(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 7. The lead pushes a repair after the held review and an operator answers recheck:
    the item goes to its checks, then to a review of the new head (handed the held finding as
    data), and only that review's approval merges it."""

    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": HOLD_REVIEW}
        async with world(tmp_path, adopted=None, actions=actions) as w:  # the shipped table
            service = Service(w)
            try:
                await _held(w, service)
                head = _lead_pushes(w, "sortyard/ITEM-1", "secured.txt")
                _recheck(w)
                await drive(w, service, lambda: _state(w) == "merged", "the rechecked merge")
            finally:
                await service.kill()
            # The person's stay gave the slot back: the work goes through the queue (admitted).
            after = _after_the_hold(w)
            assert after[:3] == ["decision", "checking", "reviewing"], after
            assert after[-2:] == ["merging", "merged"] and "fixing" not in after, after
            last = [b for b in w.ran if b["mode"] == "review"][-1]
            assert last["head"] == head, last  # the review was pinned to the lead's head
            # The held finding is handed as data by its reference, as the item's redacted
            # findings path serves it (R7): never the reviewer's words or key.
            text = last["text"]
            assert "Findings, as data" in text and "reviewed under that hold" in text, text
            assert '"ref": "held-' in text and '"served": {' in text, text
            assert "logs a token" not in text and '"leak"' not in text, text
            assert w.repo.pulls[0].merged

    asyncio.run(scenario())


@requires_postgres
def test_a_recheck_of_a_held_review_with_no_new_head_is_the_no_progress_decision(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 8. No head was pushed since the held review: the checks pass on the same head, and
    the item goes to the no-progress decision (a person's), never to a merge or a review."""

    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": HOLD_REVIEW}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            service = Service(w)
            try:
                await _held(w, service)
                reviews = len([b for b in w.ran if b["mode"] == "review"])
                _recheck(w)
                await drive(
                    w,
                    service,
                    lambda: "escalated" in _after_the_hold(w),
                    "the no-progress decision",
                )
            finally:
                await service.kill()
            after = _after_the_hold(w)
            assert after[:4] == ["decision", "checking", "decision", "escalated"], after
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert item["question"]["cause"] == "no-progress", item["question"]
            assert len([b for b in w.ran if b["mode"] == "review"]) == reviews
            assert not w.repo.pulls[0].merged

    asyncio.run(scenario())


def _ended_after_the_hold(w: World) -> bool:
    after = _after_the_hold(w)
    return "escalated" in after or "merged" in after


@requires_postgres
def test_an_approval_under_the_hold_that_names_no_held_finding_resolved_never_merges(
    tmp_path: pathlib.Path,
) -> None:
    """R9, held-blockers-cleared-by-omission: the review of the lead's new head approves, but
    its checked names none of the held findings. Omission is no answer: the item goes to a
    person, its question unanswered-after-fix, and the head is not merged."""

    async def scenario() -> None:
        review = "review-held-approve-bare"
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": review}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            service = Service(w)
            try:
                await _held(w, service)
                head = _lead_pushes(w, "sortyard/ITEM-1", "secured.txt")
                _recheck(w)
                await drive(w, service, lambda: _ended_after_the_hold(w), "the bare approval")
            finally:
                await service.kill()
            after = _after_the_hold(w)
            assert after[:5] == ["decision", "checking", "reviewing", "decision", "escalated"]
            assert "merging" not in after and not w.repo.pulls[0].merged, after
            last = [b for b in w.ran if b["mode"] == "review"][-1]
            assert last["head"] == head and "reviewed under that hold" in last["text"]
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]

    asyncio.run(scenario())


@requires_postgres
def test_a_waiver_of_the_held_head_authorizes_no_later_head(tmp_path: pathlib.Path) -> None:
    """R9, hold-bypassed-on-head-move: an admin's checked waiver names the held head, but the
    branch moved on before the checks. The new head is reviewed under the hold (a full review,
    the held findings handed by reference), and an approval that disposes of none of them
    merges nothing."""

    async def scenario() -> None:
        review = "review-held-approve-bare"
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": review}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            service = Service(w)
            try:
                await _held(w, service)
                head = _lead_pushes(w, "sortyard/ITEM-1", "secured.txt")
                sent = {"answer": "waive", "reason": "the held finding is accepted as is"}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "admin", sent)
                assert reply.status in (200, 201, 202), reply.body
                await drive(w, service, lambda: _ended_after_the_hold(w), "the waived hold")
            finally:
                await service.kill()
            after = _after_the_hold(w)
            assert "merged" not in after and not w.repo.pulls[0].merged, after
            # The waiver's checks see the new head; the merge gate sends it to a review, never to
            # a merge, and that review holds it for a person.
            assert after[:5] == [
                "decision",
                "checking-after-fix",
                "reviewing",
                "decision",
                "escalated",
            ], after
            last = [b for b in w.ran if b["mode"] == "review"][-1]
            assert last["head"] == head and "reviewed under that hold" in last["text"]
            assert "since" not in last  # a full review, never only the diff since the waiver
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert item["stop"]["fired"]["outcome"] == "unanswered-after-fix", item["stop"]

    asyncio.run(scenario())


@requires_postgres
def test_a_recheck_with_no_new_head_red_on_the_base_is_the_no_progress_decision(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 8, same-head-recheck-misses-no-progress: no head was pushed since the held review,
    and the checks of that head now fail as the base's do (red on the base). The recheck is
    still no new input: the no-progress decision, never the wait on the base."""
    from tests.test_red_carries_failure import LOG

    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": HOLD_REVIEW}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            service = Service(w)
            try:
                await _held(w, service)
                w.fake.granted["walwarden"]["actions"] = "read"
                said = {"title": "T", "summary": "S"}
                base = w.repo.refs["refs/heads/main"]
                w.fake.check(w.repo, base, "test", "failure", output=said, log=LOG)
                held = w.repo.pulls[0].head
                w.fake.check(w.repo, held, "test", "failure", again=True, output=said, log=LOG)
                _recheck(w)
                await drive(
                    w, service, lambda: "escalated" in _after_the_hold(w), "the no-progress"
                )
            finally:
                await service.kill()
            after = _after_the_hold(w)
            assert after[:4] == ["decision", "checking", "decision", "escalated"], after
            assert "waiting-on-base" not in after, after
            item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
            assert item["question"]["cause"] == "no-progress", item["question"]

    asyncio.run(scenario())


def test_the_hold_is_kept_only_on_a_table_that_offers_recheck_after_the_fix() -> None:
    """post-fix-recheck-changes-pinned-replay: an item pinned to the table before this change
    (its decision does not offer recheck for unanswered-after-fix) keeps no post-fix hold, so a
    recheck it could always ask replays as it ran; the shipped table keeps it."""
    from sortyard.kernel.item import hold_routed
    from sortyard.kernel.states import load, shipped_text

    text = shipped_text()
    assert hold_routed(load(text))
    row = 'unanswered-after-fix = ["recheck", "direct",'
    assert row in text
    before = text.replace(row, 'unanswered-after-fix = ["direct",')
    assert not hold_routed(load(before))


def test_an_approval_is_recovered_whole_with_what_it_names_resolved() -> None:
    """R9, whole-result-recovery-skips-approvals: an approval whose message names a whole result
    is read back from the kept log (its digest, outcome, head and count checked), and the held
    references it names resolved come from there; one that does not match goes to a person."""
    from sortyard.kernel.item import RESULT_UNREADABLE
    from sortyard.lane.jobs import RESULT_CONTAINER
    from sortyard.lane.worker import FULL_MARKER, Launcher
    from sortyard.services import worker as entry

    head = "a" * 40
    refs = sorted(f"held-{100000 + n}-0" for n in range(300))  # more than a message holds
    checked = [f"{r}: secured by the lead's commit" for r in refs]
    said = json.dumps({"verdict": "approve", "checked": checked, "evidence": ["ls"]})
    result = entry._verdict(said, head)
    assert isinstance(result, entry.Whole) and "resolved" not in result, result
    assert result.whole["resolved"] == refs
    line = FULL_MARKER + entry.full_line(result.whole)
    reply = {"outcome": "approved", "detail": {"head": head}}
    stay = {"tenant": "t", "item": "i", "dispatch": 1, "state": "reviewing",
            "detail": {"outcomes": ["approved", "findings", RESULT_UNREADABLE]}}  # fmt: skip

    class Kept:
        def __init__(self, lines: list[tuple[str, str]]) -> None:
            self._full_log = lambda *_: lines

        @staticmethod
        def _clock() -> float:
            return 0.0

    kept: Any = Kept([(RESULT_CONTAINER, line)])
    got = Launcher._whole(kept, stay, "job", json.dumps(dict(result)), reply)
    assert got["outcome"] == "approved", got
    assert got["detail"]["resolved"] == refs
    # Of another head than the message's: unreadable, a person decides.
    other = {"outcome": "approved", "detail": {"head": "b" * 40}}
    seen = Launcher._whole(kept, stay, "job", json.dumps(dict(result)), other)
    assert seen["outcome"] == RESULT_UNREADABLE, seen
    # No full-result line kept: unreadable too, never the approval read from its message.
    gone: Any = Kept([])
    seen = Launcher._whole(gone, stay, "job", json.dumps(dict(result)), reply)
    assert seen["outcome"] == RESULT_UNREADABLE, seen
