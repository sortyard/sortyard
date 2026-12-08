"""Acceptance (owner intent I123, the job-log addendum): a worker Job's log is kept, masked, and
read live and after the pod is gone.

All of ours is real and in-process (tests/runtime_harness.py): the API service, the kernel
service with its observer loop, the engine, a fresh Postgres, and the real `sortyard-worker`
entry point running the Job's three containers. The outside is the strict Kubernetes fake
(tests/fake_jobs.py), which keeps what each container prints as a kubelet would and serves it as
the API server's documented pod log read. The operator's side is the real `sortyard logs`
command line against the real API.

The flow: an item's build Job runs; while it runs its agent prints lines (one of them holding a
credential), and `sortyard logs ITEM --follow`, started before, prints them as the observer keeps
them; the Job ends, the follow prints its last lines and exits 0; the log is complete, masked at
rest and in every read; it is still read whole after the Job and its pod are deleted; and the
item's stop (its build changed nothing: a person decides) links to that dispatch's log.
"""

from __future__ import annotations

import asyncio
import io
import pathlib
import threading
from typing import Any

import pytest

from sortyard.lane.jobs import ITEM_LABEL, KubeJobs
from sortyard.lane.worker import item_label
from sortyard.services import cli
from tests.api_harness import WS
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.test_api_contract import check_response

ITEM = "LOG-1"
SECRET = "ghp_" + "A1b2C3d4E5" * 4  # credential-shaped: a GitHub token by its prefix
SAID = f"pushing with {SECRET} now"


def job_of(w: World) -> str | None:
    """The item's one Job in the cluster, if it has one."""
    label = item_label(WS, ITEM)
    for name in w.cluster.names("job"):
        if w.cluster.get("job", name)["metadata"]["labels"].get(ITEM_LABEL) == label:
            return name
    return None


class Follow:
    """`sortyard logs ITEM --follow` running beside the test, as an operator's terminal."""

    def __init__(self) -> None:
        self.out, self.err = io.StringIO(), io.StringIO()
        self.code: int | None = None
        argv = ["logs", ITEM, "--follow", "--every", "0.05"]
        self.thread = threading.Thread(target=self._run, args=(argv,), daemon=True)
        self.thread.start()

    def _run(self, argv: list[str]) -> None:
        self.code = cli.main(argv, stdout=self.out, stderr=self.err)

    def printed(self) -> str:
        return self.out.getvalue()


async def until(what: str, check: Any, seconds: float = 30.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not check():
        assert loop.time() < end, f"timed out waiting for {what}"
        await asyncio.sleep(0.05)


@requires_postgres
def test_a_jobs_log_is_followed_live_kept_masked_after_the_pod_and_linked_from_the_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Job's containers print (a credential among it); `sortyard logs ITEM --follow` prints
    the lines live and exits once the Job has ended; the log is complete, masked, survives the
    Job and its pod, and the item's stop links to it."""

    async def scenario() -> None:
        # The build agent says something and commits nothing: no-change, a person decides.
        async with world(tmp_path, adopted=None, actions={"build": f"say:{SAID}"}) as w:
            monkeypatch.setenv("SORTYARD_URL", w.api.base)
            monkeypatch.setenv("SORTYARD_WORKSPACE", WS)
            monkeypatch.setenv("SORTYARD_TOKEN", w.api.tokens["viewer"])
            w.held.add(ITEM)  # the pod does not run its worker yet
            assert w.admit(ITEM).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: job_of(w) is not None, "the build Job")
                job = job_of(w)
                assert job is not None
                follow = Follow()  # before anything is printed: it waits for the log
                # The agent container prints while the Job runs: a line, and one not ended.
                w.cluster.write(job, "agent", f"live: {SAID}\nhalf a li")
                await service.run_pass()
                await until("the live line", lambda: "live: pushing with" in follow.printed())
                live = follow.printed()
                assert not w.cluster.get("job", job)["status"].get("conditions")  # still running
                assert follow.code is None and follow.thread.is_alive()
                assert SECRET not in live and "live: pushing with *** now" in live
                assert "half a li" not in live  # a line is kept once it has ended
                # The pod runs its worker to the end; the build changed nothing.
                w.held.discard(ITEM)
                await drive(w, service, lambda: w.states().get(ITEM) == "decision", "the decision")
            finally:
                await service.kill()
            await asyncio.to_thread(follow.thread.join, 30)
            assert follow.code == 0, follow.err.getvalue()
            printed = follow.printed()
            assert SECRET not in printed and printed.startswith(live)
            # The line not ended goes on with what the worker's agent printed next.
            assert "agent: half a lipushing with *** now" in printed
            assert w.api.tokens["viewer"] not in printed

            # Read back: complete, every container's lines, masked; nothing unmasked at rest.
            read = w.api.ws("GET", f"/items/{ITEM}/log", "viewer")
            assert read.status == 200, read.body
            check_response("getItemLog", read)
            body = read.body
            assert body["complete"] is True and body["item_id"] == ITEM
            dispatch = body["dispatch"]
            assert {line["container"] for line in body["lines"]} >= {"clone", "agent", "push"}
            assert [line["seq"] for line in body["lines"]] == list(range(1, body["next"] + 1))
            assert SECRET not in str(body) and any("***" in x["text"] for x in body["lines"])
            with w.connect() as conn:
                stored = conn.execute("SELECT string_agg(text, '\n') FROM sortyard.job_log_line")
                assert SECRET not in str(stored.fetchone())
            # A read from a line on gives the rest only.
            rest = w.api.ws("GET", f"/items/{ITEM}/log?dispatch={dispatch}&after=2", "viewer")
            assert rest.body["lines"] == body["lines"][2:] and rest.body["complete"] is True

            # The Job and its pod are deleted: the log is read the same.
            KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token).delete(job)
            assert w.cluster.names("job") == [] and w.cluster.names("pod") == []
            assert w.api.ws("GET", f"/items/{ITEM}/log", "viewer").body == body
            code, again = await asyncio.to_thread(run_logs)
            assert code == 0 and again == printed

            # The item stopped (a decision), and its stop links to the dispatch's log.
            item = w.api.ws("GET", f"/items/{ITEM}", "viewer")
            stop = item.body["stop"]
            assert stop is not None and stop["phase"] == "building"
            assert stop["log"] == f"/v1/workspaces/{WS}/items/{ITEM}/log?dispatch={dispatch}"
            assert w.api.call("GET", stop["log"], "viewer").body == body

    asyncio.run(scenario())


def run_logs() -> tuple[int, str]:
    out = io.StringIO()
    return cli.main(["logs", ITEM], stdout=out), out.getvalue()


def test_logs_refuses_usage_and_names_what_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without its settings the command says which to set (exit 2); a refusal exits 1."""
    for name in ("SORTYARD_URL", "SORTYARD_WORKSPACE", "SORTYARD_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    err = io.StringIO()
    assert cli.main(["logs", ITEM], stderr=err) == 2
    assert "SORTYARD_URL" in err.getvalue()
    monkeypatch.setenv("SORTYARD_URL", "http://127.0.0.1:9")  # nothing listens
    monkeypatch.setenv("SORTYARD_WORKSPACE", WS)
    monkeypatch.setenv("SORTYARD_TOKEN", "t0ken-value")
    err = io.StringIO()
    assert cli.main(["logs", ITEM], stderr=err) == 1
    assert "t0ken-value" not in err.getvalue()


@requires_postgres
def test_a_log_is_kept_once_whatever_overlaps_and_ends_at_its_cap_with_one_marker() -> None:
    """Reads that overlap keep each line once (lines of one time counted); a private key
    printed over lines is masked whole; past the cap one marker line ends the log."""
    from datetime import UTC, datetime, timedelta

    import psycopg

    from sortyard.kernel.store import LOG_SELF, LOG_TRUNCATED, JobLogs, read_log
    from sortyard.lane.worker import masked_lines
    from sortyard.redaction import masked
    from tests.api_harness import ITEM as SEEDED
    from tests.api_harness import running_api

    apis = running_api()
    api = next(apis)
    try:
        logs = JobLogs(lambda: psycopg.connect(api.conninfo), cap=40)
        t0 = datetime(2026, 12, 8, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=1)
        first = [("agent", t0, "one"), ("agent", t0, "two")]
        assert logs.append(WS, SEEDED, 1, first) == 2
        # The next read overlaps: both lines of t0 again, then a third of t0 and one later.
        again = [*first, ("agent", t0, "three"), ("agent", t1, "four"), ("push", t0, "p")]
        assert logs.append(WS, SEEDED, 1, again) == 3
        assert logs.append(WS, SEEDED, 1, again) == 0
        texts, in_key = masked_lines(
            ["key: -----BEGIN RSA PRIVATE KEY-----", "MIIEow", "-----END RSA PRIVATE KEY-----"],
            False,
            masked,
        )
        assert texts == ["key: ***", "***", "***"] and in_key is False
        assert masked_lines(["-----BEGIN PRIVATE KEY-----"], False, masked)[1] is True
        # Past 40 bytes: the marker, and nothing after it.
        t2 = t1 + timedelta(seconds=1)
        long = [("agent", t2, "x" * 30), ("agent", t2, "y")]
        assert logs.append(WS, SEEDED, 1, long) == 1
        assert logs.append(WS, SEEDED, 1, [("agent", t2 + timedelta(seconds=1), "z")]) == 0
        assert logs.mark(WS, SEEDED, 1).done
        with api.db() as conn:
            lines, complete = read_log(conn, WS, SEEDED, 1)
        assert [x["text"] for x in lines] == ["one", "two", "three", "four", "p", LOG_TRUNCATED]
        assert lines[-1]["container"] == LOG_SELF and complete is False
        logs.complete(WS, SEEDED, 1)
        with api.db() as conn:
            assert read_log(conn, WS, SEEDED, 1, after=5)[1] is True
            assert read_log(conn, WS, SEEDED, 1, after=4)[1] is True
            assert read_log(conn, WS, SEEDED, 1, after=4, limit=1)[1] is False
    finally:
        next(apis, None)
