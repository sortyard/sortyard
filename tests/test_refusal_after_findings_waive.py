"""After findings on a head, a refusal on that head plus an automatic waive cannot merge it.

sy-refusal-after-findings-waive (Codex review of PR #364): a review gave findings on head H; a
later review of the same H was refused, and a pinned decision policy answered the refusal
`waive` itself. The waive leads through checking-after-fix to merging, and the merge adapter
took H for reviewed (the last verdict, findings, was on H), so H merged with no approval (R9).

Now the item workflow gates every route into a merge stay at one place: the stay is entered
only with a candidate head a completed review of the item approved, exactly, and records it
(`approved_head`) as the merge adapter's sole authorization. A head no review saw is reviewed
first; one a review gave findings on and none approved goes to a person.

The workflow runs real on the shipped table (the owners and the decision service scripted, the
decision answering as a pinned automatic policy would); the merge adapter runs real against the
fake GitHub; the shipped table passes the definitions check.
"""

from __future__ import annotations

from typing import Any

from sortyard import definitions
from sortyard.kernel import item
from sortyard.kernel.states import shipped, shipped_text
from sortyard.lane.github import MergeAdapter
from tests.test_item_workflow import Fakes, first, stopped_or_merged
from tests.test_lane_github import BRANCH, call, world

H, H2 = "c" * 40, "e" * 40
WHY = "This content was flagged for possible cybersecurity risk. Try rephrasing the request."
# The pinned automatic policy's answers, as the decision service gives them: no person's
# request, so no checked waiver of anything.
RECHECK = {"answer": "recheck", "reverse": "Send the item a decision request."}
WAIVE = {"answer": "waive", "reverse": "Send the item a decision request."}


def green(head: str) -> dict[str, Any]:
    return {"outcome": "green", "detail": {"head": head}}


def findings_on(head: str) -> dict[str, Any]:
    found = [first("naming")]
    return {"outcome": "findings", "detail": {"head": head, "finding": "naming", "findings": found}}


def refused_on(head: str) -> dict[str, Any]:
    return {"outcome": "refused", "detail": {"head": head, "reason": WHY}}


def _history(after_waive: list[Any], reviews: list[Any]) -> Fakes:
    """Findings on H, a fix that leaves H as it was, the checks again, a review of H refused,
    and the automatic waive: then `after_waive` from the checks after it."""
    return Fakes(
        script={
            "checking": [green(H), green(H)],
            "reviewing": [findings_on(H), refused_on(H), *reviews],
            "fixing": [{"outcome": "no-change", "detail": {"head": H}}],
            "checking-after-fix": after_waive,
        },
        decisions=[RECHECK, WAIVE],
    )


def test_case_1_findings_then_a_refusal_on_the_same_head_and_an_automatic_waive_never_merge() -> (
    None
):
    fakes = _history([green(H)] * 4, [])
    ended = stopped_or_merged(fakes, shipped())
    states = fakes.states()
    assert ended == "escalated", states
    assert "merging" not in states and "merged" not in states, states
    assert not fakes.calls_for("merging")
    # The refusal was waived automatically, the item went to its checks, and stopped there.
    at = states.index("checking-after-fix")
    assert states[at - 2 : at] == ["reviewing", "decision"], states
    assert states[at:] == ["checking-after-fix", "decision", "escalated"], states
    gated = [e for e in fakes.events if e.get("cause") == item.UNAPPROVED]
    assert len(gated) == 1 and gated[0]["state"] == "decision", gated
    assert H in gated[0]["detail"]["reason"]


def test_case_2_a_new_head_approved_by_its_own_review_merges_that_head() -> None:
    approval = {"outcome": "approved", "detail": {"head": H2}}
    fakes = _history([green(H2)], [approval])
    # The merge adapter, given no approved head for H2, sends it to a review of its diff since
    # H (the lane's fix-diff baseline: H and its findings).
    fakes.script["merging"] = [{"outcome": "unreviewed", "detail": {"head": H2, "since": H}}]
    ended = stopped_or_merged(fakes, shipped())
    states = fakes.states()
    assert ended == "merged", states
    at = states.index("checking-after-fix")
    assert states[at:] == ["checking-after-fix", "merging", "reviewing", "merging", "merged"]
    unauthorized, authorized = fakes.calls_for("merging")
    assert item.APPROVED not in unauthorized["detail"], unauthorized
    assert authorized["detail"][item.APPROVED] == H2 and authorized["detail"]["head"] == H2
    review = fakes.calls_for("reviewing")[-1]
    assert review["detail"]["recorded"] is None


def test_holds_r9_the_merge_adapter_merges_only_the_recorded_approved_head() -> None:
    """The stay's recorded approved head is the adapter's sole merge authorization: a live head
    that differs, a base update's merge included, goes to a review, never merged."""
    takes = ["conflict", "merged", "moved", "unreviewed"]
    with world() as w:
        pull = w.open()
        approved = pull.head
        w.fake.push(w.repo, "main")
        w.fake.land(w.repo, pull)  # GitHub's branch update: a merge of the base on top
        w.fake.check(w.repo, pull.head, "test")
        adapter = MergeAdapter(w.port, w.target_of, reviewed_of=lambda tenant, item: approved)
        stay = call("merging", head=approved, outcomes=takes, **{item.APPROVED: approved})
        reply = adapter(stay)
        assert reply is not None and reply["outcome"] == "unreviewed", reply
        assert w.calls("pulls/merge") == 0 and not w.repo.pull_of(BRANCH).merged
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        adapter = MergeAdapter(w.port, w.target_of, reviewed_of=lambda tenant, item: pull.head)
        stay = call("merging", head=pull.head, outcomes=takes, **{item.APPROVED: pull.head})
        reply = adapter(stay)
        assert reply is not None and reply["outcome"] == "merged", reply
    with world() as w:  # no approved head recorded for the stay: reviewed, never merged
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        adapter = MergeAdapter(w.port, w.target_of, reviewed_of=lambda tenant, item: pull.head)
        reply = adapter(call("merging", head=pull.head, outcomes=takes))
        assert reply is not None and reply["outcome"] == "unreviewed", reply
        assert w.calls("pulls/merge") == 0


def test_the_shipped_table_passes_the_definitions_check() -> None:
    errors, record = definitions.check(definitions.STATE_TABLE, shipped_text())
    assert errors == [] and record is not None
    table = shipped()
    assert item.refusal_routed(table, "reviewing")
    assert table.states["decision"].next["waive"] == "checking-after-fix"
    assert table.states["checking-after-fix"].next["green"] == "merging"
