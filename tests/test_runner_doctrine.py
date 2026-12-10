"""The runner doctrine reaches every brief, and a review names the rule a finding breaks.

The lead, 12-08 3:05 PM ET: designs written into one person's answer per held review were
doctrine in the wrong place, re-derived per item. They now live as numbered rules
(projects/sortyard/RUNNER-DOCTRINE.md in noncelogic/meta-harness), which the deployment gives
the kernel (`kernel.worker.doctrine`). Every build, fix and review brief carries them; a review
finding that breaks one names it (`rule`), and the fix is told to make that rule hold.
"""

from __future__ import annotations

import asyncio
import pathlib

from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

DOCTRINE = (
    "# Sortyard runner doctrine\n\n"
    "- **R5. Work is never discarded.** Commits an agent made are pushed whether the round "
    "ends done, stuck or at its limit.\n"
)


def _state(w: World) -> str | None:
    return w.states().get("ITEM-1")


@requires_postgres
def test_every_brief_carries_the_doctrine_and_a_finding_keeps_the_rule_it_breaks(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": "review-rule"}
        async with world(tmp_path, adopted=None, actions=actions, doctrine=DOCTRINE) as w:
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) in {"merged", "escalated"}, "ended")
            finally:
                await service.kill()
            assert _state(w) == "merged", w.path("ITEM-1")
            modes = [b["mode"] for b in w.ran]
            assert {"build", "review", "fix"} <= set(modes), modes
            for made in w.ran:  # build, review, fix, the review of the fix's diff
                assert "R5. Work is never discarded." in made["text"], made["mode"]
            review, diff_review = [b for b in w.ran if b["mode"] == "review"]
            assert '"rule": "R<n>"' in review["text"]
            # The review of the fix's diff ran, and carried the doctrine too.
            assert "fix-diff-review" in diff_review["text"]
            assert "R5. Work is never discarded." in diff_review["text"]
            assert "follow the brief and the spec" in review["text"]
            # The fix gets the finding with the rule it breaks, and is told to make it hold;
            # a "rule" that names no rule is not kept.
            (fix,) = [b for b in w.ran if b["mode"] == "fix"]
            handed = {f["key"]: f for f in fix["finding"]["findings"]}
            assert handed["drops-work"]["rule"] == "R5", handed
            assert "rule" not in handed["naming"], handed
            assert "fixed when that rule holds everywhere it applies" in fix["text"]
            runs = w.api.ws("GET", "/items/ITEM-1/runs", "viewer").body["items"]
            assert runs  # the item ran through the API's real path

    asyncio.run(scenario())


def test_a_deployment_with_no_doctrine_briefs_as_before() -> None:
    """No doctrine configured: the briefs carry none (a deployment opts in)."""
    from sortyard.services.kernel import worker_config

    config = worker_config('[agents]\nbuild = ["b"]\nfix = ["f"]\nreview = ["r"]\n')
    assert config.doctrine == ""
    given = worker_config(
        'doctrine = "R1. One rule."\n[agents]\nbuild = ["b"]\nfix = ["f"]\nreview = ["r"]\n'
    )
    assert given.doctrine == "R1. One rule."
