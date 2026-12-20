"""Acceptance (sy-unagreed-redesign, CASE 3): a design review's objection, the reason of its
revise outcome, is written to the item's log, so a person reading GET /items/{item}/log sees
why the review did not agree. Through the real kernel service, engine and ledger, the strict
fakes and the real worker entry point (tests/runtime_harness), on the design workflow."""

from __future__ import annotations

import asyncio
import json
import pathlib
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import psycopg
import pytest

from sortyard.kernel import states
from sortyard.kernel.store import LOG_TRUNCATED, NOTE_CAP, JobLogs
from sortyard.lane.joblog import LogCollector, stamped
from sortyard.lane.jobs import KubeJobs
from sortyard.redaction import masked
from tests.api_harness import ITEM, WS, Api, running_api
from tests.fake_jobs import FakeCluster, rfc3339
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
# on them. Through real collectors (sortyard.lane.joblog.LogCollector, as the kernel runs them)
# against the Kubernetes fake and a migrated database, and the item's log as GET
# /items/{item}/log serves it. Faults are the environment's: a database connection that drops
# under a statement, a second collector whose statements land between this one's, a pod whose
# log the kubelet rotated or no longer serves, an older collector's writes (an earlier
# release, which knows no pending reads, as SQL).

DROPPED = "server closed the connection unexpectedly"
KEEP = "SELECT lines, bytes, truncated"  # a keep's first statement: its log row, locked
CURSOR = "INSERT INTO sortyard.job_log_cursor"
PEND = "INSERT INTO sortyard.job_log_pending"
PENDING = "SELECT job, container, was_at"  # what is pending, read


class Hooks:
    """What the database does under each statement of a collector's connections: `before`
    and `after` are (statement prefix, action) pairs, each run once, in order."""

    def __init__(
        self,
        before: list[tuple[str, Callable[[], None]]] | None = None,
        after: list[tuple[str, Callable[[], None]]] | None = None,
    ) -> None:
        self.before, self.after = list(before or []), list(after or [])

    def connect(self, conninfo: str) -> Callable[[], psycopg.Connection[Any]]:
        hooks = self

        class Hooked(psycopg.Connection):
            def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
                hooks._run(hooks.before, str(query))
                done = super().execute(query, *args, **kwargs)
                hooks._run(hooks.after, str(query))
                return done

        return lambda: Hooked.connect(conninfo)

    @staticmethod
    def _run(script: list[tuple[str, Callable[[], None]]], query: str) -> None:
        if script and query.startswith(script[0][0]):
            script.pop(0)[1]()


def _drop() -> None:
    raise psycopg.OperationalError(DROPPED)


def _collector(cluster: FakeCluster, connect: Callable[[], Any], stays: list[Any]) -> LogCollector:
    jobs = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    return LogCollector(jobs=jobs, logs=JobLogs(connect), stays=lambda: stays, mask=masked)


def _served(api: Api) -> dict[str, Any]:
    reply = api.ws("GET", f"/items/{SEEDED}/log?dispatch=1", "viewer")
    assert reply.status == 200, reply.body
    return dict(reply.body)


def _texts(api: Api) -> list[str]:
    return [str(line["text"]) for line in _served(api)["lines"]]


def _kept_in_order(texts: list[str], expected: list[str]) -> bool:
    """Every line read is kept, in order (`expected` a subsequence of `texts`), and nothing
    kept is a line never printed: a line read is never lost, though one may be kept twice."""
    rest = iter(texts)
    return all(line in rest for line in expected) and set(texts) <= set(expected)


def _pod(cluster: FakeCluster, job: str) -> str:
    return str(cluster._pod_of(job)["metadata"]["name"])


def _settled(api: Api) -> bool:
    """Nothing read is left uncommitted: every cursor reaches the end of every byte read."""
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute("SELECT count(*) FROM sortyard.job_log_pending").fetchone()
    return bool(row and row[0] == 0)


def _sealed(api: Api) -> tuple[bool, bool] | None:
    """The log row's (ended, incomplete): whether a gap or an end was recorded."""
    with psycopg.connect(api.conninfo) as conn:
        row = conn.execute(
            "SELECT complete_at IS NOT NULL, incomplete FROM sortyard.job_log"
            " WHERE (workspace_id, item_id, dispatch) = (%s, %s, 1)",
            (WS, SEEDED),
        ).fetchone()
    return None if row is None else (bool(row[0]), bool(row[1]))


@requires_postgres
def test_case_1_a_read_whose_keep_lost_its_connection_is_kept_by_the_next_sweep() -> None:
    """CASE 1. A fresh read of every container succeeds, then the keep's connection drops on the
    first container: the next sweep, the pod's log no longer readable, commits the same bytes of
    every container, and the cursors reach their end; the log then ends whole."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "clone", "cloned\n")
            cluster.write(job, "agent", "one\ntwo\n")
            cluster.write(job, "push", "pushed\n")
            cluster.finish(job, '{"outcome":"built"}')
            dropping = Hooks(before=[(CURSOR, _drop)]).connect(api.conninfo)
            assert _collector(cluster, dropping, [STAY]).run_pass() == 0
            assert _texts(api) == [] and not _settled(api)
            cluster.refuse[("GET", "podlog")] = 500  # the pod's log is no longer readable
            connect = partial(psycopg.connect, api.conninfo)
            _collector(cluster, connect, []).run_pass()
            assert sorted(_texts(api)) == ["cloned", "one", "pushed", "two"]
            assert _texts(api).index("one") < _texts(api).index("two")
            assert _settled(api)


@requires_postgres
def test_case_2_a_prefix_another_collector_kept_first_is_followed_by_the_rest() -> None:
    """CASE 2. Another collector, which read only the first line, commits it first: this one's
    keep is refused, and its retry against the new cursor keeps the rest, each line once."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "one\n")
            paused, go = threading.Event(), threading.Event()

            def hold() -> None:
                paused.set()  # noqa: B023
                assert go.wait(30)  # noqa: B023

            other = _collector(cluster, Hooks(before=[(KEEP, hold)]).connect(api.conninfo), [STAY])
            thread = threading.Thread(target=other.run_pass)
            thread.start()
            assert paused.wait(30)  # it read "one" and is about to keep it
            cluster.write(job, "agent", "two\nthree\n")

            def let_it_land() -> None:
                go.set()  # noqa: B023
                thread.join(30)  # noqa: B023

            this = Hooks(before=[(KEEP, let_it_land)]).connect(api.conninfo)
            _collector(cluster, this, [STAY]).run_pass()
            assert _texts(api) == ["one", "two", "three"] and _settled(api)


@requires_postgres
@pytest.mark.parametrize("seeded", [False, True], ids=["fresh", "after-a-kept-line"])
@pytest.mark.parametrize(
    ("together", "later"),
    [(False, True), (False, False), (True, True), (True, False)],
    ids=["apart-then-three", "apart-same-end", "one-time-then-three", "one-time-same-end"],
)
def test_a_prefix_only_a_rotated_away_read_had_is_never_passed_by_the_cursor(
    together: bool, later: bool, seeded: bool
) -> None:
    """R4: two collectors start at the same cursor. This one reads lines one and two and its
    keep drops; the kubelet rotates line one away, and the other reads from that cursor (two,
    and three when printed) and keeps first: line one, read and pending, is kept before them,
    never passed over by the cursor. Whether the other's read ends where this one's did (its
    pending read never written over by it), and whether one and two were printed at the same
    time (a rotated read counts the lines at a time from its own first, so a count alone never
    says which line is which). Also after a line kept before both reads (the seed): a line
    between the seed and the other's end is kept only when it is found, never because its time
    lies in the range kept."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            if seeded:
                cluster.write(job, "agent", "zero\n")
                _collector(cluster, partial(psycopg.connect, api.conninfo), [STAY]).run_pass()
                assert _texts(api) == ["zero"] and _settled(api)
                time.sleep(0.01)
            if together:
                cluster.write(job, "agent", "one\ntwo\n")
            else:
                cluster.write(job, "agent", "one\n")
                time.sleep(0.01)
                cluster.write(job, "agent", "two\n")
            paused, go = threading.Event(), threading.Event()

            def hold() -> None:
                paused.set()  # noqa: B023
                assert go.wait(30)  # noqa: B023

            # The other has found nothing pending, and is about to read the pod.
            hooks = Hooks(after=[(PENDING, lambda: None), (PENDING, hold)])
            other = _collector(cluster, hooks.connect(api.conninfo), [STAY])
            thread = threading.Thread(target=other.run_pass)
            thread.start()
            assert paused.wait(30)
            dropping = Hooks(before=[(CURSOR, _drop)]).connect(api.conninfo)
            _collector(cluster, dropping, [STAY]).run_pass()
            assert _texts(api) == ["zero"] * seeded and not _settled(api)
            if later:
                time.sleep(0.01)
                cluster.write(job, "agent", "three\n")
            printed = cluster.printed[(_pod(cluster, job), "agent")]
            del printed[: 2 if seeded else 1]  # rotated away at the source (zero, one)
            go.set()
            thread.join(30)
            expected = ["zero"] * seeded + (["one", "two", "three"] if later else ["one", "two"])
            texts = _texts(api)
            assert _settled(api)
            if together:
                # Rotated within one time, the other's read numbers "two" as this one's "one":
                # its place names another line (its text differs), so "one" is kept; "two",
                # whose place in this read the other never had, may be kept once more.
                assert _kept_in_order(texts, expected), texts
            else:
                assert texts == expected
            # Later sweeps keep nothing twice.
            _collector(cluster, partial(psycopg.connect, api.conninfo), [STAY]).run_pass()
            assert _texts(api) == texts and _settled(api)


@requires_postgres
def test_case_3_a_log_sealed_during_a_refused_read_reopens_until_its_bytes_are_kept() -> None:
    """CASE 3. An older collector keeps the first line and seals the log while this one's keep
    is refused (its connection lost): the fresh bytes stay pending, the log reopens (it is
    unfinished, and the Job is not proven collected), a reader following it is told neither
    that it is whole nor that its source is gone; the next sweep, the pod no longer readable,
    keeps the bytes, and the log ends whole."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "one\ntwo\nthree\n")
            cluster.finish(job, '{"outcome":"built"}')
            pod = _pod(cluster, job)

            def older() -> None:
                # When the line was printed, as the pod's log stamps it.
                printed = stamped(rfc3339(cluster.printed[(pod, "agent")][0][0]) + " ")[0]  # noqa: B023
                with psycopg.connect(api.conninfo) as conn:  # noqa: B023
                    key = (WS, SEEDED)
                    conn.execute(
                        "INSERT INTO sortyard.job_log_line"
                        " (workspace_id, item_id, dispatch, seq, container, at, text)"
                        " VALUES (%s, %s, 1, 1, 'agent', %s, 'one')",
                        (*key, printed),
                    )
                    conn.execute(
                        "INSERT INTO sortyard.job_log_cursor"
                        " (workspace_id, item_id, dispatch, job, container, at, seen)"
                        " VALUES (%s, %s, 1, %s, 'agent', %s, 1)",
                        (*key, f"{job}/{pod}", printed),  # noqa: B023
                    )
                    conn.execute(
                        "UPDATE sortyard.job_log SET lines = 1, bytes = 3,"
                        " complete_at = now(), incomplete = false,"
                        " drained = array_append(drained, %s)"
                        " WHERE (workspace_id, item_id, dispatch) = (%s, %s, 1)",
                        (job, *key),  # noqa: B023
                    )
                _drop()

            refused = Hooks(before=[(KEEP, older)]).connect(api.conninfo)
            logs = JobLogs(partial(psycopg.connect, api.conninfo))
            _collector(cluster, refused, [STAY]).run_pass()
            served = _served(api)
            assert [line["text"] for line in served["lines"]] == ["one"]
            assert served["complete"] is False and served["incomplete"] is False
            assert _sealed(api) == (True, False) and not _settled(api)
            assert logs.unfinished() == [(WS, SEEDED, 1)]
            assert not logs.collected(WS, SEEDED, 1, job)
            cluster.refuse[("GET", "podlog")] = 500
            _collector(cluster, partial(psycopg.connect, api.conninfo), []).run_pass()
            served = _served(api)
            assert [line["text"] for line in served["lines"]] == ["one", "two", "three"]
            assert _settled(api) and logs.unfinished() == []
            assert served["complete"] is True and served["incomplete"] is False


@requires_postgres
def test_case_4_no_gap_is_recorded_while_a_read_is_pending() -> None:
    """CASE 4. Another collector has read the pod and written its read, not committed yet, when
    the pod goes and this collector's sweep, the stay closed, ends the log: the end waits for the
    read and records no gap while it is uncommitted (the other's keep then drops); the next
    sweep keeps the read and only then records the gap, after it."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "one\n")
            pended = threading.Event()

            def slow_commit() -> None:
                pended.set()  # noqa: B023
                time.sleep(1.5)  # the read is written, its transaction still open

            # Its keep then drops: its read stays pending, uncommitted to the kept log.
            hooks = Hooks(before=[(CURSOR, _drop)], after=[(PEND, slow_commit)])
            other = _collector(cluster, hooks.connect(api.conninfo), [STAY])
            thread = threading.Thread(target=other.run_pass)
            thread.start()
            assert pended.wait(30)
            cluster.fail(job, gone=True)  # the pod is gone: what it printed is no longer read
            connect = partial(psycopg.connect, api.conninfo)
            _collector(cluster, connect, []).run_pass()
            thread.join(30)
            assert _texts(api) == [] and not _settled(api)
            served = _served(api)
            assert served["incomplete"] is False and served["complete"] is False
            assert _sealed(api) == (False, False)
            _collector(cluster, connect, []).run_pass()
            assert _texts(api) == ["one"]
            assert _settled(api) and _sealed(api) == (True, True)
            assert _served(api)["incomplete"] is True


@requires_postgres
def test_a_line_not_ended_when_the_pod_went_is_kept_before_the_gap() -> None:
    """R4: a running container's last line, not ended yet, is held back from the kept log but
    durable; the pod goes before it ends: the log keeps what was read of it, then the gap."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "one\nhalf a li")
            connect = partial(psycopg.connect, api.conninfo)
            _collector(cluster, connect, [STAY]).run_pass()
            assert _texts(api) == ["one"] and not _settled(api)
            cluster.write(job, "agent", "ne\ntwo\n")
            _collector(cluster, connect, [STAY]).run_pass()
            assert _texts(api) == ["one", "half a line", "two"] and _settled(api)
            cluster.write(job, "agent", "cut sh")
            _collector(cluster, connect, [STAY]).run_pass()
            cluster.fail(job, gone=True)
            _collector(cluster, connect, []).run_pass()
            assert _texts(api) == ["one", "half a line", "two", "cut sh"]
            assert _settled(api) and _served(api)["incomplete"] is True


@requires_postgres
@pytest.mark.parametrize("seeded", [False, True], ids=["fresh", "after-a-kept-line"])
def test_a_repeated_line_is_let_go_only_once_its_own_place_is_kept(seeded: bool) -> None:
    """R4: a read's lines are matched by their place in the container's log (the time and the
    sequence number at it), never by time and text: this collector reads "repeat", "middle",
    "repeat", printed at one time, and its keep drops; the kubelet rotates the first "repeat"
    away, and the other, which read after that, keeps "middle", "repeat" first. Each line this
    one read is kept in order, so the cursor never passes one of the three lines read with
    only two of them kept, though the retry sees one of them as a repeated text kept already."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            if seeded:
                cluster.write(job, "agent", "zero\n")
                _collector(cluster, partial(psycopg.connect, api.conninfo), [STAY]).run_pass()
                assert _texts(api) == ["zero"]
                time.sleep(0.01)
            cluster.write(job, "agent", "repeat\nmiddle\nrepeat\n")
            paused, go = threading.Event(), threading.Event()

            def hold() -> None:
                paused.set()  # noqa: B023
                assert go.wait(30)  # noqa: B023

            hooks = Hooks(after=[(PENDING, lambda: None), (PENDING, hold)])
            other = _collector(cluster, hooks.connect(api.conninfo), [STAY])
            thread = threading.Thread(target=other.run_pass)
            thread.start()
            assert paused.wait(30)
            dropping = Hooks(before=[(CURSOR, _drop)]).connect(api.conninfo)
            _collector(cluster, dropping, [STAY]).run_pass()
            assert not _settled(api)
            printed = cluster.printed[(_pod(cluster, job), "agent")]
            del printed[: 2 if seeded else 1]  # rotated away at the source (zero, a repeat)
            go.set()
            thread.join(30)
            connect = partial(psycopg.connect, api.conninfo)
            _collector(cluster, connect, [STAY]).run_pass()
            texts = _texts(api)
            expected = ["zero"] * seeded + ["repeat", "middle", "repeat"]
            assert _settled(api) and _kept_in_order(texts, expected), texts
            assert texts.count("repeat") >= 2, texts
            _collector(cluster, connect, [STAY]).run_pass()
            assert _texts(api) == texts and _settled(api)


@requires_postgres
def test_a_read_past_the_cap_is_kept_whole_and_later_reads_are_not_stored() -> None:
    """R4: the cap only stops new reads being stored. A read that crosses it is kept whole
    (every byte of it was read), then the marker; nothing is left pending, and what the pod
    prints after the cut is neither stored nor pending."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "".join(f"{n:04d}{'x' * 96}\n" for n in range(30)))
            connect = partial(psycopg.connect, api.conninfo)
            jobs = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
            logs = JobLogs(connect, cap=1000)
            collector = LogCollector(jobs=jobs, logs=logs, stays=lambda: [STAY], mask=masked)
            collector.run_pass()
            texts = _texts(api)
            assert texts[-1] == LOG_TRUNCATED and len(texts) == 31 and _settled(api)
            cluster.write(job, "agent", "after the cut\n")
            collector.run_pass()
            assert _texts(api) == texts and _settled(api)


@requires_postgres
def test_the_cap_never_ends_a_log_nor_records_a_gap_while_a_read_is_pending() -> None:
    """R4: a collector's keep of the agent's output crosses the cap; its keep of the push
    output then drops, so that read is pending when the log is cut. Neither the cut nor an end
    asked for then seals the log as whole or records a gap, and the Job is not proven
    collected: the next sweep, the pod no longer readable, keeps the pending read past the cut,
    and only then may the gap be recorded."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "".join(f"{n:04d}{'x' * 96}\n" for n in range(30)))
            cluster.write(job, "push", "pushed\n")
            cluster.finish(job, '{"outcome":"built"}')
            jobs = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
            dropping = Hooks(before=[(CURSOR, lambda: None), (CURSOR, _drop)])
            logs = JobLogs(dropping.connect(api.conninfo), cap=1000)
            LogCollector(jobs=jobs, logs=logs, stays=lambda: [STAY], mask=masked).run_pass()
            texts = _texts(api)
            assert texts[-1] == LOG_TRUNCATED and "pushed" not in texts and not _settled(api)
            plain = JobLogs(partial(psycopg.connect, api.conninfo), cap=1000)
            assert plain.state(WS, SEEDED, 1).truncated
            for incomplete in (True, False):
                plain.end(WS, SEEDED, 1, incomplete=incomplete)
                assert _sealed(api) == (False, False)
            served = _served(api)
            assert served["complete"] is False and served["incomplete"] is False
            assert plain.unfinished() == [(WS, SEEDED, 1)]
            assert not plain.collected(WS, SEEDED, 1, job)
            cluster.refuse[("GET", "podlog")] = 500  # the pod's log is no longer readable
            LogCollector(jobs=jobs, logs=plain, stays=lambda: [], mask=masked).run_pass()
            texts = _texts(api)
            assert _settled(api) and texts.index("pushed") > texts.index(LOG_TRUNCATED)
            plain.end(WS, SEEDED, 1, incomplete=True)
            assert _sealed(api) == (True, True)


@requires_postgres
def test_a_final_read_with_nothing_new_still_keeps_a_pending_read_first() -> None:
    """R4: a final read whose keep dropped leaves its read pending; the kubelet then has nothing
    more to give (rotated away): the next final read, finding nothing new, lets the Job go only
    once the pending read is kept."""
    for api in running_api():
        with FakeCluster() as cluster:
            job = launched(cluster)
            cluster.write(job, "agent", "one\ntwo\n")
            cluster.finish(job, '{"outcome":"built"}')
            jobs = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
            status = jobs.results(job)
            assert status is not None
            dropping = Hooks(before=[(CURSOR, _drop)]).connect(api.conninfo)
            with pytest.raises(psycopg.OperationalError):
                _collector(cluster, dropping, [STAY]).final_read(WS, SEEDED, 1, job, status)
            cluster.printed[(_pod(cluster, job), "agent")].clear()  # rotated away
            collector = _collector(cluster, partial(psycopg.connect, api.conninfo), [STAY])
            assert collector.final_read(WS, SEEDED, 1, job, status) is True
            assert _texts(api) == ["one", "two"] and _settled(api)
