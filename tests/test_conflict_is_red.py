"""A fix pushed while the base moved under it leaves its pull request in conflict with the base,
and GitHub starts no pull_request workflow for it: no check run ever comes.

Seen on the sortyard lane 12-08 (sy-planning-stage-2): checking-after-fix waited out its limit
for a run that never started, answered output-unavailable, and the item was escalated to a
person. Now the CI adapter answers red at once, the item goes to its fix, and the fix is told to
merge the base; once it has, CI runs on the new head and it goes on to its review.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

from sortyard.lane.jobs import BRIEF_KEY
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world


def _state(w: World) -> str | None:
    return w.states().get("ITEM-1")


def _fix_brief(w: World) -> dict[str, Any] | None:
    """The brief of the item's fix Job, once it is launched."""
    for name in w.cluster.names("configmap"):
        data = w.cluster.get("configmap", name).get("data") or {}
        if BRIEF_KEY in data and (brief := json.loads(data[BRIEF_KEY]))["mode"] == "fix":
            return dict(brief)
    return None


@requires_postgres
def test_a_pull_request_in_conflict_with_its_base_goes_to_a_fix_that_merges_the_base(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        actions = {"build": "commit:feature.txt", "fix": "commit:merged-base.txt"}
        async with world(tmp_path, adopted=None, actions=actions) as w:  # the shipped table
            admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
            assert admitted.status == 201, admitted.body
            w.ci_held = True  # the build's head waits in checking
            service = Service(w)
            try:
                await drive(w, service, lambda: _state(w) == "checking", "ITEM-1 checking")
                (pull,) = w.repo.pulls
                # The base moves under the pushed head: the pull request conflicts with it, and
                # GitHub runs no check for it (the harness's CI, like GitHub, starts none).
                w.fake.push(w.repo, "main")
                pull.conflict = True
                conflicted = pull.head
                w.ci_held = False
                w.held.add("ITEM-1:fix")
                # The adapter's next look answers red, long before the checking limit.
                await drive(w, service, lambda: _state(w) == "fixing-checks", "the fix")
                await drive(w, service, lambda: _fix_brief(w) is not None, "the fix's Job")
                brief = _fix_brief(w)
                assert brief is not None
                assert brief["mode"] == "fix", brief["mode"]
                assert "merge origin/main" in brief["text"], brief["text"]
                assert "if the change does not cause it, commit nothing" not in brief["text"]
                # The fix runs and pushes a new head on top of the merged base; GitHub then
                # finds no conflict, CI runs on that head, and it goes green to its review.
                w.held.discard("ITEM-1:fix")
                await drive(w, service, lambda: pull.head != conflicted, "the fix's push")
                pull.conflict = False
                await drive(
                    w, service, lambda: "reviewing" in w.path("ITEM-1"), "ITEM-1 green to review"
                )
            finally:
                await service.kill()
            path = w.path("ITEM-1")
            assert "decision" not in path and "escalated" not in path, path
            at = path.index("fixing-checks")
            assert path[at - 1 :] == ["checking", "fixing-checks", "checking", "reviewing"], path

    asyncio.run(scenario())
