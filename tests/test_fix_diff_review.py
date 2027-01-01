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
from sortyard.kernel.item import send_request
from sortyard.kernel.states import (
    AUTO_DIRECT_LEVEL,
    Default,
    Limit,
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
from tests.old_tables import before_rounds
from tests.pg import requires_postgres
from tests.runtime_harness import CHECK, REPO, Service, World, drive, world
from tests.test_item_workflow import OPERATOR, Fakes, kernel
from tests.worker_harness import git

ENDED = {"merged", "escalated", "withdrawn"}
# The shipped table before it counted fix rounds (tests/old_tables.py), which has no auto-direct
# (sy-fix-diff-hold-auto-direct): a person at the first hold of a fix's diff review.
BEFORE_AUTO = before_rounds()
AUTO_DIRECT = 'auto-direct = ["unanswered-after-fix"]\n'
_ALWAYS = 'always-person = { causes = ["no-progress", "output-unavailable"] }\n'


def with_auto_direct(text: str | None = None) -> str:
    """A project's own table that turns auto-direct on: the shipped one (or `text`) at rules
    level 10, its decision state naming unanswered-after-fix. Off in every shipped table."""
    text = BEFORE_AUTO if text is None else text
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
    # Marked person-only, so no route the pinned table gives unrunnable sends it to a fix (R9).
    assert escalated["detail"][policies.PERSON_ONLY_MARK] is True, escalated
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
def test_a_security_finding_the_fix_leaves_unanswered_goes_to_a_person(
    tmp_path: pathlib.Path,
) -> None:
    """The lead's decision of 12-08 10:00 AM ET: any security or data-loss finding still
    unanswered after the one fix round holds for a person, whether the first review raised it
    or the fix introduced it (seen on sortyard#268: a re-raised security finding merged as
    unanswered). The review of the fix's diff re-raises the first review's security finding, and
    so does the review of the fix the person then directs: the same stop, with the same answers,
    also on a table that names the `repeat-finding` route (sy-out-repeat-finding)."""

    def held(w: World, fixes: int) -> dict[str, Any]:
        path = w.path("ITEM-1")
        assert path[-1] == "escalated", path
        assert path.count("fixing") == fixes and "merged" not in path, path
        last = len(path) - 1 - path[::-1].index("fixing")
        after = path[path.index("reviewing", last) :]
        assert after[:2] == ["reviewing", "decision"], path
        item: dict[str, Any] = w.api.ws("GET", "/items/ITEM-1", "viewer").body
        fired = item["stop"]["fired"]
        assert fired["outcome"] == "unanswered-after-fix", fired
        assert fired["fix_diff"] == {"earlier": 1, "answered": [], "unanswered": [0]}
        return item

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

            def held_again() -> bool:
                return _state(w) in ENDED and w.path("ITEM-1").count("fixing") == 2

            try:
                await drive(w, service, lambda: _state(w) in ENDED, "the held review")
                first = held(w, fixes=1)
                sent = {"answer": "direct", "reason": "Log no token anywhere."}
                reply = w.api.ws("POST", "/items/ITEM-1/requests", "operator", sent)
                assert reply.status in (200, 201, 202), reply.body
                await drive(w, service, held_again, "the second held review")
            finally:
                await service.kill()
            second = held(w, fixes=2)
            assert second["question"]["cause"] == first["question"]["cause"]
            assert second["question"]["answers"] == first["question"]["answers"]

    asyncio.run(scenario())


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


# --- sy-scope-growth-no-hold-v2: scope growth is shown, never held on ---------------------------


# The item's scope as admitted: its repository, and only the paths the spec's work is in. The
# files the fix adds (migrations/0002_fix_attempts.sql, fix_write.py) are outside it.
NARROW = {"repositories": [REPO], "paths": ["src/"]}


async def _grown(tmp_path: pathlib.Path, review: str) -> dict[str, Any]:
    """An item admitted with a path scope (NARROW) whose one fix adds, outside it, a migration, a
    new table and a retry the spec does not name, driven to its end. What a caller sees of it,
    through the item's API reads alone: its path, the item, its runs and its findings."""
    actions = {
        "build": "commit:feature.txt",
        "fix": "commit-growth:migrations/0002_fix_attempts.sql",
        "review": review,
    }
    async with world(tmp_path, adopted=BEFORE_AUTO, actions=actions) as w:
        admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], scope=NARROW)
        assert admitted.status == 201, admitted.body
        service = Service(w)
        try:
            await drive(w, service, lambda: _stopped(w), "ITEM-1 ended")
        finally:
            await service.kill()
        item = w.api.ws("GET", "/items/ITEM-1", "viewer")
        runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer")
        findings = w.api.ws("GET", "/items/ITEM-1/findings", "viewer")
        for reply in (item, runs, findings):
            assert reply.status == 200, reply.body
        return {
            "path": w.path("ITEM-1"),
            "item": item.body,
            "runs": runs.body["items"],
            "findings": findings.body,
            "reviews": [b for b in w.ran if b["mode"] == "review"],
        }


def _shown_growth(runs: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The scope_growth lists GET /items/{id}/runs shows on the stays out of a fix."""
    return [
        run["detail"]["scope_growth"]
        for run in runs
        if run.get("from_state") == "fixing" and "scope_growth" in (run.get("detail") or {})
    ]


@requires_postgres
def test_a_fix_touching_unlisted_files_goes_on_to_review_and_merges_with_its_growth_recorded(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1: a fix touching files outside the item's admitted scope goes on to the review of its
    diff, no person stop, and the fixing run's scope_growth, as GET /items/{id}/runs shows it,
    lists the files. CASE 2: an approving review that does not mention the growth merges."""
    seen = asyncio.run(_grown(tmp_path, "review-growth-silent"))
    path = seen["path"]
    assert path[-1] == "merged", path
    assert "escalated" not in path and "decision" not in path, path
    assert "reviewing" in path[path.index("fixing") + 1 :], path
    assert seen["item"]["state"] == "merged" and not seen["item"].get("stop"), seen["item"]
    (grown,) = _shown_growth(seen["runs"])
    files = {g["path"] for g in grown}
    assert files == {"migrations/0002_fix_attempts.sql", "fix_write.py"}, grown
    assert not any(f.startswith(tuple(NARROW["paths"])) for f in files), files  # out of scope
    assert sorted(seen["reviews"][1]["scope_growth"]) == sorted(g["id"] for g in grown)


@requires_postgres
def test_a_security_finding_on_an_out_of_scope_file_is_held_under_the_finding_rules(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3: the review of a fix's diff raises a security finding on a file the fix added
    outside the item's admitted scope: the item is held for a person under the finding rules,
    as before, and the item's reads show the hold and the finding as blocking."""
    seen = asyncio.run(_grown(tmp_path, "review-growth-security"))
    path = seen["path"]
    assert path[-1] == "escalated" and path.count("fixing") == 1, path
    item = seen["item"]
    assert item["state"] == "escalated", item
    stop = item["stop"]
    assert stop["fired"]["outcome"] == "unanswered-after-fix", stop
    assert "scope-growth" not in json.dumps(stop), stop
    (growth,) = _shown_growth(seen["runs"])  # the growth is shown as in CASE 1
    assert "fix_write.py" in {g["path"] for g in growth}, growth
    held = [r for r in seen["runs"] if r.get("from_state") == "reviewing"][-1]
    assert held["state"] == "decision" and held["detail"]["rule"] == "fix-diff-review", held
    assert [f.get("kind") for f in held["detail"]["findings"]] == ["security"], held
    last = seen["findings"]["rounds"][-1]  # GET /items/{id}/findings: still open, a security one
    assert last["kind"] == "review" and last["verdict"] == "findings", last
    assert [f["kind"] for f in last["findings"]] == ["security"] and last["open"] == 1, last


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


# --- heads, and a person's granted recheck, for tests on scripted owners (_GAP and _granted are
# used by tests/test_merge_gate_rollback.py) ---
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


# sy-no-change-green-to-review (rove-1755): a fix of a red check answered no-change after the
# head's required checks went green (a re-run passed), and each continue only sent the fix again.


_LOG = (
    b"===================== short test summary info =====================\n"
    b"FAILED tests/test_widget.py::test_counts_to_ten - AssertionError: 9 != 10\n"
    b"=============== 1 failed, 12 passed in 1.00s ===============\n"
)


def _rerun_green(w: World) -> None:
    """The head's required check is run again and passes (as a re-run on GitHub would)."""

    (pull,) = [p for p in w.repo.pulls if p.open]
    w.fake.check(w.repo, pull.head, CHECK, "success", again=True)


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


def _stopped(w: World) -> bool:
    """The item ended, and an escalated end's `escalation` Event is in its timeline too. That
    Event is appended by its own step after the stay's record (`Ledger.escalate`), so a count
    of the path taken before it lands is one short, and the Event landing later reads as a new
    stay of the same `escalated` state."""
    if _state(w) not in ENDED:
        return False
    last = w.timeline("ITEM-1")[-1]["transition"]
    return _state(w) != "escalated" or last["name"] == "escalation"


# sy-fix-diff-hold-auto-direct (I140, owner intent I132): a security or data-loss finding the
# review of a fix's diff holds no longer waits for a person the first time. A table whose
# decision state sets auto-direct = ["unanswered-after-fix"] (a project's level 10 table: no
# shipped table sets it) answers direct
# itself, once per item, and the fix is handed the held findings whole; a second hold on the
# item reaches a person, as before.


def _decisions(w: World) -> list[dict[str, Any]]:
    events = w.timeline("ITEM-1")
    return [e["facts"]["decision"] for e in events if e["transition"].get("from") == "decision"]


def _red_waived_head(w: World) -> str:
    """The waived head fails its checks this time (a flaky run, say): a fix of them. The head."""
    (pull,) = [p for p in w.repo.pulls if p.open]
    failed = {"title": "1 failed", "summary": "test_widget failed"}
    log = b"FAILED tests/test_widget.py::test_counts\n"
    w.fake.check(w.repo, pull.head, CHECK, "failure", output=failed, log=log)
    w.red_once.add("ITEM-1")
    return str(pull.head)


@requires_postgres
def test_growth_accepted_by_an_approval_is_not_told_again_whatever_state_it_led_to(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 2, on the shipped table: fix round 1 grows the scope, the review of its diff accepts
    and approves, the approved head fails its checks while merging, and the fix rounds after it
    add nothing: what they commit after the approval is reviewed again before it merges, and that
    review of a fix's diff is told of no growth."""
    actions = {
        "build": "commit:feature.txt",
        "fix": "commit-growth-once:migrations/0002_fix_attempts.sql",
        "review": "review-growth-accept",
    }

    def reviews(w: World) -> list[dict[str, Any]]:
        return [b for b in w.ran if b["mode"] == "review"]

    async def scenario() -> None:
        async with world(tmp_path, adopted=None, actions=actions) as w:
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


def test_a_findings_report_never_ends_as_a_failure_it_is_read_back_or_goes_to_a_person(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R9 (review-result-lost-on-repack): a review of a fix's diff holds nine security findings
    and accepts the most scope growth ids an answer may list, so not even the whole result's
    digest fits beside them. The worker's `push` never turns the valid report into a failure
    (exit 1, no digest): it exits 0 with a result-unreadable message naming the kept log, which
    the lane reads back whole, or puts to a person, never an ordinary failed review and never
    the table's direct."""
    from sortyard.kernel.item import RESULT_UNREADABLE
    from sortyard.lane.worker import Launcher, fix_diff_bounded, outcome_of, unreadable_result
    from sortyard.services import worker as entry

    findings = _nine_security_findings(0)
    accepted = [f"scope-growth:{n}:" + "p" * 190 for n in range(16)]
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


def _without_unanswered_after_fix(unrunnable: str) -> StateTable:
    """A level 9 table pinned before checkDefinition refused it: its review takes neither
    result-unreadable nor unanswered-after-fix, and routes unrunnable to `unrunnable`."""
    table = _level_9_without_unreadable()
    reviewing = table.states["reviewing"]
    takes = {o: to for o, to in reviewing.next.items() if o != "unanswered-after-fix"}
    routed = replace(reviewing, next={**takes, "unrunnable": unrunnable})
    return replace(table, states={**table.states, "reviewing": routed})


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


def test_a_history_that_recorded_a_repeat_finding_replays_on_the_path_it_took() -> None:
    """CASE 2 of sy-out-repeat-finding (R11): no review answers `repeat-finding` any more, but a
    history the release before recorded (tests/item_pre_job_stats) may hold that signal. The
    current code replays it on the route the item's pinned table gave it then, to a person
    (STOPPED) and back to the designer (DESIGNED), with no defect, and takes each item on."""
    from sortyard.engine.testing import local_engine
    from sortyard.kernel import item as current_item
    from sortyard.kernel.item import send_outcome, start_item
    from tests import item_pre_job_stats
    from tests.test_item_workflow import SILENT, Kernel, Ruled, replayed_to_the_end, serving

    to_person = 'repeat-finding = "decision"'
    assert BEFORE_AUTO.count(to_person) == 1
    to_designer = BEFORE_AUTO.replace(to_person, 'repeat-finding = "designing"')
    tables = {"STOPPED": load(BEFORE_AUTO), "DESIGNED": load(design_stage_text(to_designer))}
    rests = {"STOPPED": "escalated", "DESIGNED": "designing"}
    found = {"outcome": "findings", "detail": {"head": LEAD, "findings": [_LEAK]}}
    fakes = Ruled(
        script={
            **{f"{name}/reviewing": [found, SILENT] for name in tables},
            "DESIGNED/designing": [{"outcome": "not-risky"}, SILENT],
            "DESIGNED/merging": [
                {"outcome": "unreviewed", "detail": {"head": HELD}},
                {"outcome": "merged", "detail": {"head": REPAIRED}},
            ],
            "STOPPED/merging": [{"outcome": "unreviewed", "detail": {"head": HELD}}],
        }
    )
    repeated = {"head": HELD, "rule": "repeat-finding", "findings": [_LEAK], "repeated": [0]}

    def path(name: str) -> list[str]:
        return [e["state"] for e in fakes.events if e["item"] == name]

    async def scenario() -> list[Any]:
        async with local_engine() as local:
            engine = local.engine
            old = Kernel(engine, None, fakes)  # type: ignore[arg-type]  # no clock is moved
            started = {}
            async with serving(engine, fakes, item_pre_job_stats, *tables.values()):
                for name, table in tables.items():
                    started[name] = await start_item(engine, name, tenant="acme", table=table)
                    while len([c for c in fakes.calls_for("reviewing") if c["item"] == name]) < 2:
                        await asyncio.sleep(0.05)
                    await old.idle_in(started[name], "reviewing")
                    await send_outcome(
                        engine,
                        started[name],
                        state="reviewing",
                        outcome="repeat-finding",
                        detail=repeated,
                    )
                    await old.idle_in(started[name], rests[name])
            async with serving(engine, fakes, current_item, *tables.values()):
                await send_request(
                    engine,
                    started["STOPPED"],
                    request_id="r1",
                    answer="withdraw",
                    reason="",
                    by=OPERATOR,
                )
                await send_outcome(
                    engine, started["DESIGNED"], state="designing", outcome="not-risky"
                )
                return [await replayed_to_the_end(engine, i) for i in started.values()]

    ends = asyncio.run(asyncio.wait_for(scenario(), 120))
    assert [(r.status, r.defect) for r in ends] == [("completed", None)] * 2
    to_review = ["building", "checking", "reviewing"]
    again = [*to_review, "fixing", "checking-after-fix", "merging", "reviewing"]
    stopped = ["decision", "escalated", "decision", "withdrawn"]
    assert path("STOPPED") == ["planning", "admitted", *again, *stopped]
    redesigned = ["designing", *to_review, "merging", "merged"]
    assert path("DESIGNED") == ["planning", "admitted", "designing", *again, *redesigned]


_UNREADABLE = {
    "outcome": "unanswered-after-fix",
    "detail": {"head": HELD, "reason": "unreadable", policies.PERSON_ONLY_MARK: True},
}


_EXPIRY = timedelta(seconds=3)  # long enough to change the code serving the item before it fires


def _level_9_timed_wait() -> StateTable:
    """A level 9 table accepted by checkDefinition (no result-unreadable): its decision's
    on-repeat answer leads to waiting, whose timer (_EXPIRY) defaults to fixing."""
    table = _level_9_without_unreadable()
    decision = table.states["decision"]
    assert decision.default is not None
    states = dict(table.states)
    default = replace(decision.default, on_repeat="wait")
    next_ = {a: ("waiting" if to == "escalated" else to) for a, to in decision.next.items()}
    states["decision"] = replace(decision, default=default, next=next_)
    states["waiting"] = replace(
        states["waiting"],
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


@pytest.mark.parametrize(
    "held", [_held(dropped=None), dict(_LEGACY_UNREADABLE)], ids=["held", "legacy-unreadable"]
)
def test_a_person_only_stop_entered_under_the_base_code_is_held_when_its_timer_fires_after(
    held: dict[str, Any],
) -> None:
    """R9 (review-result-lost-on-repack), checked at expiry: a level 9 item whose fix's diff
    review is person-only (a held security finding; the legacy form of an unreadable result,
    unrunnable with only its head and reason) entered its on-repeat wait under the base code
    (tests/item_pre_person_stop), its timer armed, defaulting to fixing. The current code is
    deployed, and the timer fires: the item is held for a person, no second fixer is dispatched
    and no request is made on its behalf. The history replays with no defect."""
    from sortyard.engine.testing import local_engine
    from sortyard.kernel import item as current_item
    from sortyard.kernel.item import start_item
    from tests import item_pre_person_stop
    from tests.test_item_workflow import Kernel, serving

    table = _level_9_timed_wait()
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
                await old.idle_in(identifier, "waiting")
            async with serving(engine, fakes, current_item):
                await asyncio.sleep(_EXPIRY.total_seconds() * 2)  # the timer passes
                return await engine.recorded(identifier)

    recorded = asyncio.run(asyncio.wait_for(scenario(), 120))
    assert recorded.defect is None, recorded
    assert recorded.status == "running", recorded
    states = fakes.states()
    # Still held for a person: in the wait (a held review, held at expiry), or at the person's
    # stop the fix's dispatch sends it to (the legacy form, which the expiry does not classify:
    # its default's fix has nothing to fix, so it is held at dispatch).
    stop = "escalated" if held["outcome"] == "unrunnable" else "waiting"
    assert states[-1] == stop, states
    assert len(fakes.calls_for("fixing")) == 1  # only the first fix: no second fixer
    assert not any(e.get("cause") == "request" for e in fakes.events), fakes.events


def test_a_base_history_whose_timer_took_the_default_replays_as_it_ran() -> None:
    """Replay safety of the expiry hold (EXPIRY_HOLD_PATCH): an item whose person-only wait's
    timer took the default to fixing under the base code (tests/item_pre_person_stop) replays
    that path under the current code, with no defect, and finishes."""
    from sortyard.engine.testing import local_engine
    from sortyard.kernel import item as current_item
    from sortyard.kernel.item import send_outcome, start_item
    from tests import item_pre_person_stop
    from tests.test_item_workflow import SILENT, Kernel, replayed_to_the_end, serving

    table = _level_9_timed_wait()
    fakes = Fakes(
        script={
            "reviewing": [
                {"outcome": "findings", "detail": {"head": LEAD, "findings": [_LEAK]}},
                dict(_UNREADABLE),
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


# sy-fix-diff-judges-against-base (lead, 2026-12-20): "previously supported" and "regression"
# are relative to the base branch. The review of a fix's diff is told the base branch, the merge
# base and the rule, with what the branch adds relative to the merge base. These run the real
# worker on a CLI whose `gate` command the item's own rounds add and remove (CASE 1), with a
# reviewer that checks the base tip as its brief says.

SERVE = (
    "import argparse\n\n\ndef main():\n"
    '    sub = argparse.ArgumentParser().add_subparsers()\n    sub.add_parser("serve")\n'
)
GATE_LINE = '    sub.add_parser("gate")\n'
SEAL = '    seal = sub.add_parser(\n        "seal",\n        help="seal a verdict",\n    )\n'
# A test whose fixture names the gate command in a string: no symbol of the branch's.
FIXTURE = "CALLS = \"sub.add_parser('gate')\"\n\n\ndef test_seal():\n    pass\n"


def _push_main(w: World, files: dict[str, str]) -> None:
    """Land `files` on the remote's main, as another item's merge would."""
    other = w.root / "main-lands"
    git("clone", "-q", w.bare.as_uri(), str(other), cwd=w.root)
    for name, text in files.items():
        (other / name).write_text(text)
    git("add", ".", cwd=other)
    git("commit", "-q", "-m", "another item's merge", cwd=other)
    git("push", "-q", "origin", "main", cwd=other)


async def _run_cli(
    tmp_path: pathlib.Path,
    on_main: dict[str, str],
    build: dict[str, str],
    fixes: list[dict[str, Any]],
    check: Callable[[World, list[str]], None],
) -> None:
    """ITEM-1 on a CLI: main holds `on_main` when it is admitted, the build writes `build`, and
    the n-th fix writes the n-th map of `fixes`; a key `@main` in a fix's map lands its files on
    main while that fix runs (main moves on after the item forked), by another item's merge."""
    actions = {
        "build": "files-each:" + json.dumps([build]),
        "fix": "files-each:" + json.dumps(fixes),
        "review": "review-base-rule",
    }
    async with world(tmp_path, adopted=AUTO, actions=actions) as w:
        if on_main:
            _push_main(w, on_main)
        admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add seal")
        assert admitted.status == 201, admitted.body
        service = Service(w)
        try:
            await drive(w, service, lambda: _state(w) in ENDED, "ITEM-1 ended")
        finally:
            await service.kill()
        check(w, w.path("ITEM-1"))


def _base_records(w: World) -> list[dict[str, Any]]:
    """What followed each review's brief on its standard input, as data: the base-branch record
    of each review that was given one."""
    kept = (w.root / "review.json.stdins").read_text().splitlines()
    told = []
    for stdin in map(json.loads, kept):
        at = stdin.find("The branch against its base branch")
        told.append(
            json.loads(stdin[stdin.index("{", at) : stdin.rindex("}") + 1]) if at >= 0 else {}
        )
    return told


def _fix_diff_events(w: World) -> list[dict[str, Any]]:
    return [e["facts"]["fix_diff"] for e in w.timeline("ITEM-1") if e["facts"].get("fix_diff")]


@requires_postgres
def test_case_1_a_held_finding_about_what_the_base_never_had_closes_when_the_review_answers_it(
    tmp_path: pathlib.Path, adopts_auto: None
) -> None:
    """CASE 1. The build adds a `gate` command (and `seal`); the first fix removes `gate`. The
    review of that fix's diff holds a data-loss finding about it. The review of the next fix's
    diff is told the base branch, the base tip, the merge base and what the branch adds; it
    checks the base tip, finds main never had `gate`, and answers the held finding: it closes as
    answered on the item's timeline and the item merges, with no person's waive."""

    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "merged", path
        assert "escalated" not in path, path
        # The one decision is the table's direct at the first hold: no person, no waive.
        assert [(d.get("answer"), d.get("source")) for d in _decisions(w)] == [("direct", "table")]
        first, held, answering = [b for b in w.ran if b["mode"] == "review"]
        assert "Judge regressions" not in first["text"] and "base_adds" not in first
        for made in (held, answering):
            assert made["base_adds"] is True
            assert "Judge regressions against the base branch main" in made["text"]
            assert "never had is not a finding" in made["text"]
            assert "git show origin/main:<path>" in made["text"]
        assert '"key": "gate-drops"' in answering["text"]
        # What the reviewer was given on its standard input: the base, its tip, the merge base
        # (the one git reads in the remote) and what the branch adds; `gate` is not there, and a
        # string naming it in a test fixture is no symbol.
        told = _base_records(w)
        assert told[0] == {}
        tip = git("rev-parse", "main", cwd=w.bare).strip()
        fork = git("merge-base", "main", answering["head"], cwd=w.bare).strip()
        assert told[2] == {
            "base": "main",
            "base_tip": tip,
            "merge_base": fork,
            "added_paths": ["cli.py", "fix.txt", "tests/test_cli.py"],
            "added_symbols": ["main", "seal", "serve", "test_seal"],
            "also_on_base_tip": [],
        }
        # The caller sees the held finding answered.
        answered = _fix_diff_events(w)[-1]
        assert answered == {"earlier": 1, "answered": [0], "unanswered": []}, answered

    with_gate = SERVE + GATE_LINE + SEAL
    asyncio.run(
        _run_cli(
            tmp_path,
            {},
            {"cli.py": with_gate, "tests/test_cli.py": FIXTURE},
            [{"cli.py": SERVE + SEAL}, {}],
            check,
        )
    )
