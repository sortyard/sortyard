"""Acceptance (sy-unagreed-redesign, CASE 3): a design review's objection, the reason of its
revise outcome, is kept on the item's log, and a person reading GET /items/{item}/log is told
that the review asked for a change, never in the reviewer's words (R7).
Through the real kernel service, engine and ledger, the strict fakes and the real worker entry
point (tests/runtime_harness), on the design workflow."""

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
from sortyard.services import worker as entry
from tests.api_harness import ITEM, WS, running_api
from tests.kernel_db import enter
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
ASKED = "The review asked for a change. Its findings are listed above."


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
            # Each review's objection is kept on that review's log: the revision it asked for and
            # the one that stopped for a person (unagreed), once each. A reader is told of it in
            # one fixed line, without the reviewer's words (R7).
            for dispatch, reason in zip(reviews, (FIRST, SECOND), strict=True):
                lines = logged(w, "RISKY-L", dispatch)
                assert lines.count(ASKED) == 1 and reason not in str(lines), lines
                with w.connect() as conn:
                    kept = conn.execute(
                        "SELECT count(*) FROM sortyard.job_log_line WHERE item_id = %s"
                        " AND dispatch = %s AND text = %s",
                        ("RISKY-L", dispatch, f"design-review asked for a revision: {reason}"),
                    ).fetchone()
                assert kept == (1,), kept
            # The default read (the latest dispatch with a log) shows the last objection.
            latest = w.api.ws("GET", "/items/RISKY-L/log", "viewer").body
            assert any(line["text"] == ASKED for line in latest["lines"]), latest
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

        # What a review prints is not served with its log: neither its answer nor the records of
        # its result, which stay stored whole for the kernel to recover it from (R7, R9).
        enter(partial(psycopg.connect, api.conninfo), ITEM, "admitted")
        enter(partial(psycopg.connect, api.conninfo), ITEM, "reviewing")
        with psycopg.connect(api.conninfo) as conn:
            row = conn.execute("SELECT max(sequence) FROM sortyard.item_run").fetchone()
        assert row is not None
        secret = "the handler trusts its caller"
        packed = json.dumps({"outcome": "findings", "findings": [{"key": "k", "text": secret}]})
        whole = f"{entry.FULL_MARKER}{entry.full_line(json.loads(packed))}"
        logs = JobLogs(partial(psycopg.connect, api.conninfo))
        for dispatch in (row[0], row[0] + 7):  # a review's log, and another Job's
            said = f"I found that {secret}" if dispatch == row[0] else "done"
            failed = "estate-agent: review failed: Codex refused the review: "
            forged = f"estate-agent: {said}"  # a prefix says nothing of who wrote the line
            for container, printed_there in (
                ("clone", ["cloned"]),
                ("agent", ["estate-agent: progress +1s turn 1", said, failed + said, forged]),
                ("push", [whole, packed]),
            ):
                stamped = [(t0, text) for text in printed_there]
                logs.keep(WS, ITEM, dispatch, "j", container, None, stamped, (t0, len(stamped)))
            # Sortyard's own lines: a review's log shows only its fixed texts.
            noted = f"a new line of the kernel's: {said}"
            for own in (LOG_TRUNCATED, noted):
                assert logs.note(WS, ITEM, dispatch, own) is True
            read = api.ws("GET", f"/items/{ITEM}/log?dispatch={dispatch}", "viewer").body
            texts = [str(line["text"]) for line in read["lines"]]
            shown = ASKED if dispatch == row[0] else noted
            assert texts[7:] == [LOG_TRUNCATED, shown], texts
            assert len(texts) == 9 and texts[:2] == ["cloned", "estate-agent: progress +1s turn 1"]
            assert texts[3].startswith(failed)
            assert secret not in str(texts) and entry.FULL_MARKER not in str(texts)
            with psycopg.connect(api.conninfo) as conn:
                kept = conn.execute(
                    "SELECT string_agg(text, '|') FROM sortyard.job_log_line WHERE dispatch = %s",
                    (dispatch,),
                ).fetchone()
            assert kept is not None and whole in kept[0] and packed in kept[0]
            assert noted in kept[0]
