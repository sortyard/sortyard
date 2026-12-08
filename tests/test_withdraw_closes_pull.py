"""Withdrawing an item closes its pull request, with a comment giving the reason (12-08 trial).

Seen in the I123 trial: a withdrawn item's pull request stayed open (#256, #252, #242, #240 and
older), so the repository listed ended work as if it were in flight. Now the kernel comments on
the pull request with why the item was withdrawn and closes it, keeping the branch, and the
item's timeline records it once. A pull request someone closed already is left as it is.
"""

from __future__ import annotations

import asyncio
import pathlib
from typing import Any

from sortyard.lane.github import branch_of
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

REASON = "Did not converge: the guard needs a re-spec naming its cases."


def _withdraw(w: World, item: str) -> Any:
    body = {"answer": "withdraw", "reason": REASON}
    return w.api.ws("POST", f"/items/{item}/requests", "operator", body)


def _closed_events(w: World, item: str) -> list[dict[str, Any]]:
    return [e for e in w.timeline(item) if e["transition"]["name"] == "pull-closed"]


@requires_postgres
def test_withdrawing_an_item_closes_its_pull_request_with_the_reason(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:  # the shipped table
            w.env["SORTYARD_OBSERVER_INTERVAL_SECONDS"] = "0.1"  # the closer's own pace
            for item in ("ITEM-1", "ITEM-2"):
                admitted = w.admit(item, needs=["secret:MODEL_API_KEY"])
                assert admitted.status == 201, admitted.body
            w.ci_held = True  # both wait in checking with their pull requests open
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: all(w.states().get(i) == "checking" for i in ("ITEM-1", "ITEM-2")),
                    "both items checking",
                )
                first, second = (w.repo.pull_of(branch_of(i)) for i in ("ITEM-1", "ITEM-2"))
                assert first.open and second.open
                # Someone closes ITEM-2's pull request by hand before it is withdrawn.
                second.open = False
                for item in ("ITEM-1", "ITEM-2"):
                    assert _withdraw(w, item).status == 202
                await drive(w, service, lambda: bool(_closed_events(w, "ITEM-1")), "ITEM-1's close")
                # Further passes change nothing: one comment, one Event each.
                for _ in range(3):
                    await service.run_pass()
                    await w.turn()
                    await asyncio.sleep(0.15)
            finally:
                await service.kill()
            assert w.states() == {"ITEM-1": "withdrawn", "ITEM-2": "withdrawn"}
            assert not first.open and not first.merged
            (said,) = first.comments
            assert REASON in said and "ITEM-1" in said and branch_of("ITEM-1") in said
            assert w.repo.refs.get(f"refs/heads/{branch_of('ITEM-1')}")  # the branch is kept
            (event,) = _closed_events(w, "ITEM-1")
            assert event["facts"]["closed"] is True and event["facts"]["reason"] == REASON
            assert event["facts"]["pull_number"] == first.number
            # Closed by hand already: the record says so, and nothing is added to it.
            left = w.api.ws("GET", "/items/ITEM-2", "viewer").body["detail"]["left_open"]
            assert left["pull_state"] == "closed", left
            assert second.comments == [] and _closed_events(w, "ITEM-2") == []

    asyncio.run(scenario())
