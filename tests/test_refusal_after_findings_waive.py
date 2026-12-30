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

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from sortyard import definitions
from sortyard.kernel import item
from sortyard.kernel.states import shipped, shipped_text, to_record
from sortyard.lane.github import MergeAdapter
from tests.test_item_workflow import Fakes, first, kernel, stopped_or_merged, until
from tests.test_lane_github import BRANCH, call, world

pytestmark = pytest.mark.usefixtures("held_table")  # the table items under way keep (SY-DEC-049)


@pytest.fixture(autouse=True)
def _routed(monkeypatch: pytest.MonkeyPatch) -> None:
    """These items start with the merge gate's routes (chart `mergeGate.routes`). Without them
    (the default until a rollback target has the gate), tests/test_merge_gate_rollback.py."""
    monkeypatch.setenv(item.MERGE_GATE_ENV, "true")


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


def _reviewed(head: str) -> Callable[[str, str], str | None]:
    """The item's record of its last review's head, as the merge adapter reads it."""
    return lambda tenant, item: head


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
    ended = stopped_or_merged(fakes, shipped())
    states = fakes.states()
    assert ended == "merged", states
    # H2, which no review saw, is reviewed before any merge stay is entered for it: for its
    # diff since H (the fix-diff baseline: H and its findings), then merged on its approval.
    at = states.index("checking-after-fix")
    assert states[at:] == ["checking-after-fix", "reviewing", "merging", "merged"], states
    (authorized,) = fakes.calls_for("merging")
    assert authorized["detail"][item.APPROVED] == H2 and authorized["detail"]["head"] == H2
    assert fakes.calls_for("reviewing")[-1]["detail"]["since"] == H
    review = fakes.calls_for("reviewing")[-1]
    assert review["detail"]["recorded"] is None


def test_a_later_review_s_findings_supersede_an_earlier_approval_of_the_same_head() -> None:
    """Approved on H, then a fresh review of H (the merge adapter sent it back) gives findings:
    findings are H's effective verdict, so a fix that leaves H as it was and an automatic
    waive never merge it."""
    fakes = Fakes(
        script={
            "checking": [green(H)],
            "reviewing": [{"outcome": "approved", "detail": {"head": H}}, findings_on(H)],
            "merging": [{"outcome": "unreviewed", "detail": {"head": H, "since": H}}],
            "fixing": [{"outcome": "no-change", "detail": {"head": H}}],
            "checking-after-fix": [green(H)] * 3,
        },
        decisions=[WAIVE, WAIVE],
    )
    ended = stopped_or_merged(fakes, shipped())
    states = fakes.states()
    assert ended == "escalated" and "merged" not in states, states
    assert len(fakes.calls_for("merging")) == 1, states  # the first, approved stay's only
    at = states.index("checking-after-fix")
    assert states[at:] == ["checking-after-fix", "decision", "escalated"], states
    assert [e["cause"] for e in fakes.events if e["state"] == "decision"][-1] == item.UNAPPROVED


def test_a_history_from_before_the_gate_replays_as_it_ran_and_its_stay_authorizes_nothing() -> None:
    """A workflow started before the gate's routes (no MERGE_GATE in its start) takes the same
    steps it took then, so Temporal resumes it; its merge stay names no approved head, and the
    merge adapter merges nothing on it, whatever the table's merging takes."""
    fakes = _history([green(H)], [])

    async def scenario() -> None:
        table = shipped()
        async with kernel(fakes, table) as k:
            arg = {
                "item": "ITEM-1",
                "tenant": "acme",
                "risk_tier": "medium",
                "table": to_record(table),
                "decision_default": None,
            }
            await k.engine.start(item.ITEM_WORKFLOW, item.workflow_id("acme", "ITEM-1"), arg)
            await until(lambda: asyncio.sleep(0, fakes.calls_for("merging")), bool, "a merge stay")

    asyncio.run(scenario())
    states = fakes.states()
    at = states.index("checking-after-fix")
    assert states[at : at + 2] == ["checking-after-fix", "merging"], states  # as it ran
    (stay,) = fakes.calls_for("merging")
    assert stay["detail"][item.APPROVED] is None, stay
    for outcomes in (["conflict", "merged", "moved", "unreviewed"], ["conflict", "merged"]):
        with world() as w:
            pull = w.open()
            w.fake.check(w.repo, pull.head, "test")
            adapter = MergeAdapter(w.port, w.target_of, reviewed_of=_reviewed(pull.head))
            detail = {**stay["detail"], "head": pull.head, "outcomes": outcomes}
            reply = adapter(call("merging", **detail))
            assert reply is not None and reply["outcome"] != "merged", reply
            assert w.calls("pulls/merge") == 0 and not w.repo.pull_of(BRANCH).merged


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
    for adapter_of in (lambda w: MergeAdapter(w.port, w.target_of), None):
        # A level 9 stay with no approval recorded (None), on a table whose merging takes no
        # `unreviewed`, or with no record of the review: never merged on the stay's head.
        with world() as w:
            pull = w.open()
            w.fake.check(w.repo, pull.head, "test")
            none: dict[str, Any] = {item.APPROVED: None}
            if adapter_of is None:
                adapter = MergeAdapter(w.port, w.target_of, reviewed_of=_reviewed(pull.head))
                stay = call("merging", head=pull.head, **none)
            else:
                adapter = adapter_of(w)
                stay = call("merging", head=pull.head, outcomes=takes, **none)
            reply = adapter(stay)
            assert reply is not None and reply["outcome"] != "merged", reply
            assert w.calls("pulls/merge") == 0 and not w.repo.pull_of(BRANCH).merged


def test_the_shipped_table_passes_the_definitions_check() -> None:
    errors, record = definitions.check(definitions.STATE_TABLE, shipped_text())
    assert errors == [] and record is not None
    table = shipped()
    assert item.refusal_routed(table, "reviewing")
    assert table.states["decision"].next["waive"] == "checking-after-fix"
    assert table.states["checking-after-fix"].next["green"] == "merging"


def test_a_held_fix_diff_review_takes_back_an_earlier_approval_of_its_head() -> None:
    """Approved on H, then a review of a fix's diff on the same H holds it (a security finding
    left unanswered after the fix): H's earlier approval no longer counts, so an automatic
    waive of the hold and green checks on H never merge it; only a fresh approval or a checked
    admin waiver of the hold would."""
    held = {
        "outcome": item.UNANSWERED_AFTER_FIX,
        "detail": {
            "head": H,
            "rule": item.FIX_DIFF_RULE,
            "cause": item.UNANSWERED_AFTER_FIX,
            "findings": [{**first("leak"), "kind": "security"}],
            "reason": "a security finding is open after the fix",
        },
    }
    fakes = Fakes(
        script={
            "checking": [green(H)],
            "reviewing": [{"outcome": "approved", "detail": {"head": H}}, held],
            "merging": [{"outcome": "unreviewed", "detail": {"head": H, "since": H}}],
            "fixing": [{"outcome": "no-change", "detail": {"head": H}}] * 2,
            "checking-after-fix": [green(H)] * 3,
        },
        decisions=[WAIVE, WAIVE, WAIVE],
    )
    ended = stopped_or_merged(fakes, shipped())
    states = fakes.states()
    assert ended == "escalated" and "merged" not in states, states
    assert len(fakes.calls_for("merging")) == 1, states  # the first, approved stay's only


def test_an_old_merge_stay_naming_no_approved_head_never_merges_after_green_checks() -> None:
    """A level 9 merge stay recorded before the gate names no approved head at all (no key):
    the adapter never falls back to the stay's head, whatever the table's merging takes, and
    a stay with no head (a dispatched outcome routed to merging with no candidate) neither.
    A stay of a table before level 9 (no key, no outcomes: version 8 pins never carry either)
    merges as it was pinned to, its head once checked green (estate-gitops#464)."""
    with world() as w:
        pull = w.open()
        w.fake.check(w.repo, pull.head, "test")
        adapter = MergeAdapter(w.port, w.target_of, reviewed_of=_reviewed(pull.head))
        reply = adapter(call("merging", head=pull.head))
        assert reply is not None and reply["outcome"] == "merged", reply
    for outcomes in (["conflict", "merged", "moved", "unreviewed"], ["conflict", "merged"]):
        for with_head in (True, False):
            with world() as w:
                pull = w.open()
                w.fake.check(w.repo, pull.head, "test")
                adapter = MergeAdapter(w.port, w.target_of, reviewed_of=_reviewed(pull.head))
                detail: dict[str, Any] = {"head": pull.head} if with_head else {}
                if outcomes is not None:
                    detail["outcomes"] = outcomes
                reply = adapter(call("merging", **detail))
                assert reply is not None and reply["outcome"] != "merged", reply
                assert w.calls("pulls/merge") == 0 and not w.repo.pull_of(BRANCH).merged
