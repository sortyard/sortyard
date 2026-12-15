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
import pathlib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sortyard.kernel import policy as policies
from sortyard.kernel.item import rules_of, send_request
from sortyard.kernel.states import State, StateTable, load, shipped, shipped_text
from sortyard.report import exit_report
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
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
    tmp_path: pathlib.Path,
) -> None:
    """CASE 8: the same recheck with no new head since the held review goes to the no-progress
    decision, as a person's again; no review and no fix is run on the held head."""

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
    """A request is put to the table's first decision state: recheck is offered for
    unanswered-after-fix only when that decision routes it, whatever a later one routes."""
    table = shipped()
    decision = table.states["decision"]
    no_route = replace(decision, next={k: v for k, v in decision.next.items() if k != "recheck"})
    later = replace(decision, name="decision-late")

    def with_states(*first: State) -> StateTable:
        rest = {n: s for n, s in table.states.items() if n != "decision"}
        return replace(table, states={**{s.name: s for s in first}, **rest})

    cause = policies.UNANSWERED_AFTER_FIX
    answers = {cause: ["withdraw"]}
    assert "recheck" not in policies.offered(answers, cause, with_states(no_route, later))
    assert "recheck" in policies.offered(answers, cause, with_states(later, no_route))
    assert "recheck" in policies.offered(answers, cause, table)
