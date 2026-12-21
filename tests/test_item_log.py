"""Acceptance (sy-unagreed-redesign, CASE 3; sy-design-routing-narrow, CASE 4): a design
review's objection, the reason of its revise outcome, is read through the item's findings
(GET /items/{item}/findings), never copied onto a dispatch's log; the log notes the kernel
writes are kept to the dispatch's cap. Through the real kernel service, engine and ledger,
the strict fakes and the real worker entry point (tests/runtime_harness), on the design workflow."""

from __future__ import annotations

import asyncio
import json
import pathlib
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import psycopg

from sortyard.kernel import states
from sortyard.kernel.store import LOG_TRUNCATED, NOTE_CAP, JobLogs
from tests.api_harness import ITEM, WS, running_api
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
def test_the_design_reviews_objection_is_in_the_item_findings_not_its_log(
    tmp_path: pathlib.Path,
) -> None:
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
            # No kernel note copies an objection onto a review's dispatch log (R7,
            # sy-design-routing-narrow): the log holds what the Job printed, as for every Job.
            for dispatch in reviews:
                lines = logged(w, "RISKY-L", dispatch)
                assert not any("asked for a revision" in line for line in lines), lines
            # Each objection is its review's one finding, read through the item's findings.
            found = w.api.ws("GET", "/items/RISKY-L/findings", "viewer")
            assert found.status == 200, found.body
            designed = {
                r["dispatch"]: r for r in found.body["rounds"] if r["kind"] == "design-review"
            }
            for dispatch, reason in zip(reviews, (FIRST, SECOND), strict=True):
                assert [f["text"] for f in designed[dispatch]["findings"]] == [reason]
            w.verify()

    asyncio.run(scenario())


@requires_postgres
def test_the_objection_is_kept_on_a_log_its_jobs_filled_to_the_cap() -> None:
    """A design review whose Job printed past the dispatch's cap: the log is cut (its marker),
    and the objection the workflow goes on from is still kept after it, bounded by itself,
    masked text as given, once, and readable through GET /items/{item}/log."""
    for api in running_api():
        logs = JobLogs(partial(psycopg.connect, api.conninfo), cap=40)
        t0 = datetime(2026, 12, 15, tzinfo=UTC)
        printed = [(t0 + timedelta(seconds=n), f"printed line {n}") for n in range(8)]
        logs.keep(WS, ITEM, 3, "j", "agent", None, printed, (t0, 1))
        objection = f"design-review asked for a revision: {FIRST}"
        assert logs.note(WS, ITEM, 3, objection) is True
        assert logs.note(WS, ITEM, 3, objection) is False  # once
        long = "design-review asked for a revision: " + "x" * (2 * NOTE_CAP)
        assert logs.note(WS, ITEM, 3, long) is True
        reply = api.ws("GET", f"/items/{ITEM}/log?dispatch=3", "viewer")
        assert reply.status == 200, reply.body
        texts = [str(line["text"]) for line in reply.body["lines"]]
        assert LOG_TRUNCATED in texts and texts.count(objection) == 1, texts
        assert texts.index(objection) > texts.index(LOG_TRUNCATED)
        assert len(texts[-1].encode()) == NOTE_CAP and texts[-1].startswith(long[:40])
