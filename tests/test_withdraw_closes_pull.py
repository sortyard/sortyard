"""Withdrawing an item closes its pull request, with a comment giving the reason (12-08 trial).

Seen in the I123 trial: a withdrawn item's pull request stayed open (#256, #252, #242, #240 and
older), so the repository listed ended work as if it were in flight. Now the kernel comments on
the pull request the item left (by its recorded number) with why the item was withdrawn, and
closes it, keeping the branch. A close that fails is tried again on a later pass without a
second comment; a pull request found closed by then is left as it is; the item's timeline ends
with its withdrawal, as before.
"""

from __future__ import annotations

import asyncio
import pathlib
from typing import Any

from sortyard.lane.github import branch_of
from sortyard.lane.withdrawn import PullCloser
from sortyard.services import kernel
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

REASON = "Did not converge: the guard needs a re-spec naming its cases."
ITEMS = ("ITEM-1", "ITEM-2")  # the lane's two slots
SECRET = "ghp_" + "a" * 36  # credential-shaped text in a person's reason


def _withdraw(w: World, item: str, reason: str = REASON) -> Any:
    body = {"answer": "withdraw", "reason": reason}
    return w.api.ws("POST", f"/items/{item}/requests", "operator", body)


@requires_postgres
def test_withdrawing_an_item_closes_its_pull_request_with_the_reason(
    tmp_path: pathlib.Path,
) -> None:
    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:  # the shipped table
            # The service's own loop passes once at start (nothing withdrawn yet) and not
            # again here; the passes below are the same loop's, run by the test.
            w.env["SORTYARD_OBSERVER_INTERVAL_SECONDS"] = "3600"
            for item in ITEMS:
                admitted = w.admit(item, needs=["secret:MODEL_API_KEY"])
                assert admitted.status == 201, admitted.body
            w.ci_held = True  # each waits in checking with its pull request open
            service = Service(w)
            try:
                await drive(
                    w,
                    service,
                    lambda: all(w.states().get(i) == "checking" for i in ITEMS),
                    "the items checking",
                )
                assert _withdraw(w, "ITEM-1", f"{REASON} (token {SECRET})").status == 202
                assert _withdraw(w, "ITEM-2").status == 202
                await drive(
                    w,
                    service,
                    lambda: all(w.states().get(i) == "withdrawn" for i in ITEMS),
                    "the items withdrawn",
                )
            finally:
                await service.kill()
            first, second = (w.repo.pull_of(branch_of(i)) for i in ITEMS)
            assert first.open and second.open  # as each item left it
            # ITEM-2's pull request is closed by hand, and another opened on its branch.
            second.open = False
            w.fake.push(w.repo, branch_of("ITEM-2"))
            body = {"head": branch_of("ITEM-2"), "base": "main", "title": "by hand"}
            status, _ = w.fake._pulls_create(w.repo, {}, {}, body)
            assert status == 201
            closer = kernel.assemble(w.settings()).closer
            assert isinstance(closer, PullCloser)
            # GitHub refuses the first close of ITEM-1's: its comment is posted once all the same.
            refused = w.fake.refuse_once("pulls/update", 403)
            await asyncio.to_thread(closer.run_pass)
            assert refused() and first.open and len(first.comments) == 1
            for _ in range(2):
                await asyncio.to_thread(closer.run_pass)
            assert not first.open and not first.merged
            (said,) = first.comments  # not posted again by the retried close
            assert REASON in said and "ITEM-1" in said and branch_of("ITEM-1") in said
            assert SECRET not in said  # masked by the one redaction before it is published
            assert w.repo.refs.get(f"refs/heads/{branch_of('ITEM-1')}")  # the branch is kept
            # The pull request ITEM-2 left was closed already: nothing is posted, and the one
            # opened later on its branch is not touched.
            assert second.comments == []
            newer = w.repo.pull_of(branch_of("ITEM-2"))
            assert newer is not second and newer.open and newer.comments == []
            # The timeline still ends with each withdrawal.
            for item in ITEMS:
                assert w.timeline(item)[-1]["transition"]["to"] == "withdrawn"

    asyncio.run(scenario())


def test_an_automatic_withdrawal_says_where_the_item_was_and_what_happened() -> None:
    from sortyard.lane.withdrawn import reason_of
    from sortyard.redaction import masked

    question = {"state": "checking", "cause": "outcome", "outcome": "red", "request": None}
    said = reason_of({"answer": "withdraw", "source": "policy", "question": question}, masked)
    assert said == "Withdrawn by policy after checking: red."
    unanswered = {"state": "escalated", "cause": "limit", "action": "unanswered"}
    assert "Nobody answered" in reason_of({"source": "policy", "question": unanswered}, masked)
    assert "withheld" in reason_of({"source": "policy", "question": question})  # no redaction
