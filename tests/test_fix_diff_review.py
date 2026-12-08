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

from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

ENDED = {"merged", "escalated", "withdrawn"}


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
def test_an_earlier_finding_the_fix_leaves_unanswered_goes_to_a_person_not_a_second_round(
    tmp_path: pathlib.Path,
) -> None:
    def check(w: World, path: list[str]) -> None:
        assert path[-1] == "escalated", path
        assert path.count("fixing") == 1, path
        stop = w.api.ws("GET", "/items/ITEM-1", "viewer").body["stop"]
        assert stop["phase"] == "reviewing", stop
        assert stop["fired"]["outcome"] == "unanswered-after-fix", stop
        assert stop["fired"]["decision"] == "escalate", stop
        # The held review is a round of the item's findings, with its finding open.
        found = w.api.ws("GET", "/items/ITEM-1/findings", "viewer").body
        assert found["open"] == 1 and found["rounds"][-1]["kind"] == "review", found

    asyncio.run(_run(tmp_path, "review-reraise", check))


def test_an_item_pinned_to_a_table_without_the_outcome_still_goes_to_a_person() -> None:
    """An item admitted before the rule (its table's reviewing row names no
    unanswered-after-fix, as table 9's) is bounded too: its one route to a decision from
    reviewing, unrunnable, carries the rule and the open keys; a review of the fix's diff that
    raises only new things is approved."""
    from sortyard.lane.worker import fix_diff_bounded

    earlier = [{"key": "keep-me", "text": "t"}]
    found = {"head": "a" * 40, "findings": [{"key": "keep-me", "text": "again"}]}
    held = fix_diff_bounded({"outcome": "findings", "detail": found}, earlier, None)
    assert held is not None and held["outcome"] == "unrunnable"
    assert held["detail"]["rule"] == "fix-diff-review"
    assert held["detail"]["findings"] == [{"key": "keep-me", "text": "again"}]
    assert "keep-me" not in held["detail"]["reason"]  # finding keys are withheld from reads
    new = {"head": "a" * 40, "findings": [{"key": "nit", "text": "new"}]}
    approved = fix_diff_bounded({"outcome": "findings", "detail": new}, earlier, None)
    assert approved is not None and approved["outcome"] == "approved"
    assert approved["detail"]["noticed"] == [{"key": "nit", "text": "new"}]
    risky = {"head": "a" * 40, "findings": [{"key": "leak", "text": "t", "kind": "security"}]}
    escalated = fix_diff_bounded({"outcome": "findings", "detail": risky}, earlier, ["x"])
    assert escalated is not None and escalated["outcome"] == "unrunnable"
    # A report cut to fit may have left an earlier finding out: unknown, so a person decides.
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
    unanswered-after-fix) take the row's unrunnable to the decision, whose default would resume
    the review: the decision service answers escalate for the rule, so a person decides."""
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

    asyncio.run(_run(tmp_path, "review-reraise", check, adopted=before))
