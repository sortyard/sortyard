"""Acceptance (sy-unagreed-redesign, CASE 3): a design review's objection, the reason of its
revise outcome, is written to the item's log, so a person reading GET /items/{item}/log sees
why the review did not agree. Through the real kernel service, engine and ledger, the strict
fakes and the real worker entry point (tests/runtime_harness), on the design workflow."""

from __future__ import annotations

import asyncio
import json
import pathlib
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import psycopg

from sortyard.kernel import states
from sortyard.kernel.store import LOG_TRUNCATED, NOTE_CAP, JobLogs, PendingRead
from sortyard.lane.joblog import LogCollector
from sortyard.lane.jobs import KubeJobs
from sortyard.redaction import masked
from tests.api_harness import ITEM, WS, Api, running_api
from tests.fake_jobs import FakeCluster
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, spec, world
from tests.test_job_log import STAY, launched

SEEDED = ITEM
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


# -- sy-joblog-fresh-read-durable: bytes a collector read are durable before anything depends
# on them. Through the real collector against the Kubernetes fake, a migrated database, and the
# item's log as GET /items/{item}/log serves it.


class Dropping(JobLogs):
    """The kernel's log writer, whose keep's connection drops, or whose cursor another
    collector moves (`before`), as scripted, then keeps as it would."""

    def __init__(self, connect: Any, script: list[Any]) -> None:
        super().__init__(connect)
        self.script = script

    def keep(self, *args: Any) -> int:
        if self.script:
            step = self.script.pop(0)
            if step == "drop":
                raise psycopg.OperationalError("server closed the connection unexpectedly")
            step(self, *args)  # another collector, before this keep lands
        return super().keep(*args)


def _collector(api: Api, cluster: FakeCluster, logs: JobLogs, stays: list[Any]) -> LogCollector:
    jobs = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    return LogCollector(jobs=jobs, logs=logs, stays=lambda: stays, mask=masked)


def _served(api: Api) -> dict[str, Any]:
    reply = api.ws("GET", f"/items/{SEEDED}/log?dispatch=1", "viewer")
    assert reply.status == 200, reply.body
    return dict(reply.body)


def _texts(api: Api) -> list[str]:
    return [str(line["text"]) for line in _served(api)["lines"]]


def _reached(logs: JobLogs, read: PendingRead) -> bool:
    """Whether the committed cursor reaches the end of the read."""
    cursor = logs.cursors(WS, SEEDED, 1, read.job).get(read.container)
    return cursor is not None and cursor >= read.to


def _prefix(logs: JobLogs, *args: Any) -> None:
    """Another collector keeps only the read's first line, moving the cursor past it."""
    (read,) = logs.pending(WS, SEEDED, 1)
    at, cursor, text = read.lines[0]
    JobLogs.keep(logs, WS, SEEDED, 1, read.job, read.container, read.was, [(at, text)], cursor)


@requires_postgres
def test_case_1_a_read_whose_keep_lost_its_connection_is_kept_by_the_next_sweep() -> None:
    """CASE 1. A fresh read succeeds, then the keep's connection drops: the next sweep commits
    the same bytes (the pod's log can no longer be read) and the cursor reaches their end."""
    for api in running_api():
        connect = partial(psycopg.connect, api.conninfo)
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "one\ntwo\n")
            cluster.finish(job, '{"outcome":"built"}')
            first = Dropping(connect, ["drop"])
            assert _collector(api, cluster, first, [STAY]).run_pass() == 0
            (read,) = first.pending(WS, SEEDED, 1)
            assert not _reached(first, read) and _texts(api) == []
            cluster.refuse[("GET", "podlog")] = 500  # the pod's log is no longer readable
            logs = JobLogs(connect)
            _collector(api, cluster, logs, [STAY]).run_pass()  # its read refused
            assert _texts(api) == ["one", "two"]
            assert _reached(logs, read) and logs.pending(WS, SEEDED, 1) == []


@requires_postgres
def test_case_2_a_prefix_another_collector_kept_first_is_followed_by_the_rest() -> None:
    """CASE 2. Another collector commits only a prefix of the read first: the retry against the
    new cursor keeps the rest, each line once."""
    for api in running_api():
        connect = partial(psycopg.connect, api.conninfo)
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "one\ntwo\nthree\n")
            logs = Dropping(connect, [_prefix])
            _collector(api, cluster, logs, [STAY]).run_pass()
            assert _texts(api) == ["one", "two", "three"]
            assert logs.pending(WS, SEEDED, 1) == []


@requires_postgres
def test_case_3_a_log_sealed_during_a_refused_read_reopens_until_its_bytes_are_kept() -> None:
    """CASE 3. An older collector kept a prefix and sealed the log while this one's read was
    refused: the fresh bytes are kept, and the log reads incomplete until the cursor reaches
    them; then it ends whole."""

    def older(logs: JobLogs, *args: Any) -> None:
        _prefix(logs)
        with psycopg.connect(api.conninfo) as conn:  # an older collector: no pending reads
            conn.execute(
                "UPDATE sortyard.job_log SET complete_at = now(), incomplete = false,"
                " drained = array_append(drained, %s)"
                " WHERE (workspace_id, item_id, dispatch) = (%s, %s, 1)",
                (job, WS, SEEDED),
            )
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    for api in running_api():
        connect = partial(psycopg.connect, api.conninfo)
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "one\ntwo\nthree\n")
            cluster.finish(job, '{"outcome":"built"}')
            logs = Dropping(connect, [older])
            _collector(api, cluster, logs, [STAY]).run_pass()
            served = _served(api)
            assert [line["text"] for line in served["lines"]] == ["one"]
            assert served["complete"] is False and served["incomplete"] is True
            assert logs.unfinished() == [(WS, SEEDED, 1)]
            assert not logs.collected(WS, SEEDED, 1, job)
            (read,) = logs.pending(WS, SEEDED, 1)
            cluster.refuse[("GET", "podlog")] = 500
            _collector(api, cluster, JobLogs(connect), []).run_pass()
            served = _served(api)
            assert [line["text"] for line in served["lines"]] == ["one", "two", "three"]
            assert _reached(logs, read) and logs.pending(WS, SEEDED, 1) == []
            assert served["complete"] is True and served["incomplete"] is False


@requires_postgres
def test_case_4_no_gap_is_recorded_while_a_read_is_pending() -> None:
    """CASE 4. The Job's pod is gone and its stay has closed, but a read of it is not kept yet:
    the log neither ends incomplete (a gap) nor whole, by the collector or a direct call, until
    the cursor reaches the read's end; then the gap is recorded."""
    for api in running_api():
        connect = partial(psycopg.connect, api.conninfo)
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "one\n")
            logs = Dropping(connect, ["drop", "drop"])
            _collector(api, cluster, logs, [STAY]).run_pass()
            cluster.write(job, "agent", "two, never read\n")
            cluster.fail(job, gone=True)  # its pod is gone: what it printed last is lost
            _collector(api, cluster, logs, []).run_pass()  # the keep drops again
            logs.end(WS, SEEDED, 1, incomplete=True)
            logs.end(WS, SEEDED, 1, incomplete=False)
            served = _served(api)
            assert served["incomplete"] is False and served["complete"] is False
            assert logs.unfinished() == [(WS, SEEDED, 1)] and logs.pending(WS, SEEDED, 1)
            (read,) = logs.pending(WS, SEEDED, 1)
            _collector(api, cluster, logs, []).run_pass()
            served = _served(api)
            assert [line["text"] for line in served["lines"]] == ["one"]
            assert _reached(logs, read) and served["incomplete"] is True
