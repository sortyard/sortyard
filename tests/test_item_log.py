"""Acceptance (sy-unagreed-redesign, CASE 3): a design review's objection, the reason of its
revise outcome, is written to the item's log, so a person reading GET /items/{item}/log sees
why the review did not agree. Through the real kernel service, engine and ledger, the strict
fakes and the real worker entry point (tests/runtime_harness), on the design workflow."""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

from sortyard.kernel import states
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, spec, world

RISKY = {**spec(), "holds": ["R1"]}
DESIGN = {
    "rule": "A Job's environment holds exactly the credential resolved for its stage.",
    "place": "src/widget/env.py: environment()",
    "covers": ["the widget counts to ten with the resolved credential only"],
    "doctrine": ["R1"],
    "unchanged": ["the widget's reset"],
}
FIRST = "two places: env.py and job.py"
SECOND = "the rule still lives in job.py as well"


def said_each(*answers: dict[str, Any]) -> str:
    return "say-each:" + json.dumps([json.dumps(answer) for answer in answers])


def logged(w: World, item: str, dispatch: int) -> list[str]:
    reply = w.api.ws("GET", f"/items/{item}/log?dispatch={dispatch}", "viewer")
    assert reply.status == 200, reply.body
    return [str(line["text"]) for line in reply.body["lines"]]


@requires_postgres
def test_the_design_reviews_objection_is_in_the_item_log(tmp_path: pathlib.Path) -> None:
    async def scenario() -> None:
        second = {**DESIGN, "place": "src/widget/job.py: job()"}
        actions = {
            "design": said_each({"design": DESIGN}, {"design": second}),
            "design-review": said_each(
                {"design-review": "revise", "reason": FIRST},
                {"design-review": "revise", "reason": SECOND},
            ),
        }
        table = states.design_stage_text()
        async with world(tmp_path, adopted=table, actions=actions) as w:
            assert w.admit("RISKY-L", spec=RISKY).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: w.states().get("RISKY-L") == "escalated", "asked")
            finally:
                await service.kill()
            reviews = [b["dispatch"] for b in w.ran if b["mode"] == "design-review"]
            assert len(reviews) == 2, [b["mode"] for b in w.ran]
            # Each review's objection, on that review's log: the revision it asked for and the
            # one that stopped for a person (unagreed), once each.
            for dispatch, reason in zip(reviews, (FIRST, SECOND), strict=True):
                lines = logged(w, "RISKY-L", dispatch)
                told = f"design-review asked for a revision: {reason}"
                assert [line for line in lines if line == told] == [told], lines
            # The default read (the latest dispatch with a log) shows the last objection.
            latest = w.api.ws("GET", "/items/RISKY-L/log", "viewer").body
            told = f"design-review asked for a revision: {SECOND}"
            assert any(line["text"] == told for line in latest["lines"]), latest
            w.verify()

    asyncio.run(scenario())
