"""A person's waive ends a review the fix-diff rule held (rule fix-diff-review): the item merges.

Seen in the I123 trial on 12-08 (sy-planning-stage-3): the rule held a review of a fix's diff
for a person. The held review's outcome is not a verdict the merge reads (only an approval or
findings were), so after a waive the merge saw an unreviewed head and sent it to review again,
and the hold repeated: only direct or withdraw ended it. Now a closing answer (waive) to the held
review is what the merge reads as that head's review: the item goes to its checks and merges,
with no further review.
"""

from __future__ import annotations

import asyncio
import pathlib

from sortyard.kernel.states import shipped_text
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

ENDED = {"merged", "escalated", "withdrawn"}


def _state(w: World) -> str | None:
    return w.states().get("ITEM-1")


@requires_postgres
def test_a_waive_of_a_held_review_of_a_fix_merges_the_item_without_another_review(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        actions = {
            "build": "commit:feature.txt",
            "fix": "commit:fix.txt",
            "review": "review-introduce-security",
        }
        # The shipped table without auto-direct (sy-fix-diff-hold-auto-direct): the first hold
        # goes to a person, who waives it.
        without = shipped_text().replace('auto-direct = ["unanswered-after-fix"]\n', "")
        async with world(tmp_path, adopted=without, actions=actions) as w:
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) in ENDED, "the held review")
                held = w.path("ITEM-1")
                assert held[-1] == "escalated" and held.count("reviewing") == 2, held
                item = w.api.ws("GET", "/items/ITEM-1", "viewer").body
                assert "waive" in item["question"]["answers"], item["question"]
                sent = {"answer": "waive", "reason": "the re-raised finding is accepted as is"}
                reply = w.api.ws(
                    "POST", "/items/ITEM-1/requests", "admin", sent
                )  # a security finding
                assert reply.status in (200, 201, 202), reply.body
                await drive(w, service, lambda: _state(w) in {"merged", "withdrawn"}, "merged")
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert path[-1] == "merged", path
            # The waive ended the hold: no third review, no second fix round.
            assert path.count("reviewing") == 2 and path.count("fixing") == 1, path
            reviews = [b for b in w.ran if b["mode"] == "review"]
            assert len(reviews) == 2, [b["mode"] for b in w.ran]
            # The waive names the held review it closes (the decision stay the review went to):
            # only that hold's head is taken as reviewed, never an earlier or later one.
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            (hold,) = [
                r for r in runs if r["state"] == "decision" and r["from_state"] == "reviewing"
            ]
            waived = next(r for r in runs if (r["detail"] or {}).get("closed"))
            assert waived["detail"]["closed"]["held"] == hold["sequence"], waived["detail"]
            # The waived finding is on the item's record as closed by the waive.
            found = w.api.ws("GET", "/items/ITEM-1/findings", "viewer").body
            last = found["rounds"][-1]
            assert [f.get("closed") for f in last["findings"]] == ["waive"], found

    asyncio.run(scenario())
