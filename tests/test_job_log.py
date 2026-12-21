"""Acceptance (owner intent I123, the job-log addendum): a worker Job's log is kept, masked, and
read live and after the pod is gone.

All of ours is real and in-process (tests/runtime_harness.py): the API service, the kernel
service with its observer and its log collector, the engine, a fresh Postgres, and the real
`sortyard-worker` entry point running the Job's three containers, whose output reaches the
strict Kubernetes fake (tests/fake_jobs.py) line by line as they print it, as a kubelet keeps a
container's log. The operator's side is the real `sortyard logs` command line against the API.

The flow: an item's build Job runs; its agent prints a line holding a credential and runs on;
`sortyard logs ITEM --follow`, started before, prints that line masked while the agent still
runs; the agent ends, the follow prints the last lines and exits 0; the log is complete, masked
at rest and in every read; it is read the same after the Job and its pod are deleted; and the
item's stop (its build changed nothing: a person decides) links to that dispatch's log.

The other tests hold the collector to the rest of the review of #248: masking across lines and
restarts, a burst larger than any one read, a log whose pod is gone (incomplete, and a follower
that says so), and the command line and API reads.
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import pathlib
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard.api.handlers import log_path
from sortyard.kernel.store import LOG_SELF, LOG_TRUNCATED, JobLogs, read_log
from sortyard.lane.joblog import LogCollector, take
from sortyard.lane.jobs import DISPATCH_LABEL, ITEM_LABEL, KubeJobs
from sortyard.lane.worker import WorkerConfig, item_label, job_name, manifest
from sortyard.redaction import masked
from sortyard.services import cli
from tests.api_harness import ITEM as SEEDED
from tests.api_harness import WS, Api, running_api
from tests.fake_jobs import FakeCluster, collect_delete
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.test_api_contract import check_response
from tests.worker_harness import LANE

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

    def __init__(self, item: str = ITEM) -> None:
        self.out, self.err = io.StringIO(), io.StringIO()
        self.code: int | None = None
        argv = ["logs", item, "--follow", "--every", "0.05"]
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


def use_api(monkeypatch: pytest.MonkeyPatch, base: str, token: str) -> None:
    monkeypatch.setenv("SORTYARD_URL", base)
    monkeypatch.setenv("SORTYARD_WORKSPACE", WS)
    monkeypatch.setenv("SORTYARD_TOKEN", token)


@requires_postgres
def test_a_jobs_log_is_followed_live_kept_masked_after_the_pod_and_linked_from_the_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Job's agent prints a credential and runs on; `sortyard logs ITEM --follow` prints the
    line masked while it runs and exits once the Job has ended; the log is complete, masked,
    survives the Job and its pod, and the item's stop links to it."""
    gate = tmp_path / "let-the-agent-end"

    async def scenario() -> None:
        # The agent prints, waits for the gate, and commits nothing: no-change, a person decides.
        actions = {"build": f"say-wait:{SAID}:{gate}"}
        async with world(tmp_path, adopted=None, actions=actions) as w:
            use_api(monkeypatch, w.api.base, w.api.tokens["viewer"])
            w.held.add(ITEM)  # the pod does not run its worker yet
            assert w.admit(ITEM).status == 201
            service = Service(w)
            try:
                await drive(w, service, lambda: job_of(w) is not None, "the build Job")
                job = job_of(w)
                assert job is not None
                await service.collect_pass()  # the dispatch has a log before its first line
                follow = Follow()
                w.held.discard(ITEM)
                running = asyncio.create_task(w.turn())  # the pod runs its worker
                for _ in range(600):  # the collector passes while the agent runs
                    if "pushing with" in follow.printed():
                        break
                    await service.collect_pass()
                    await asyncio.sleep(0.05)
                live = follow.printed()
                assert "agent: pushing with *** now" in live and SECRET not in live
                assert not running.done() and not gate.exists()  # the agent is still running
                assert not w.cluster.get("job", job)["status"].get("conditions")
                assert follow.code is None and follow.thread.is_alive()
                gate.touch()  # the agent ends
                await running
                # The build changed nothing: the item stops for a person. The table may not
                # answer no-change, so the engine's decide step escalates it in the pass that
                # asks, not paced by this test: it is seen in decision or already escalated.
                await drive(
                    w,
                    service,
                    lambda: w.states().get(ITEM) in ("decision", "escalated"),
                    "the decision",
                )
                for _ in range(100):  # the stay has closed: the log ends
                    if follow.code is not None:
                        break
                    await service.collect_pass()
                    await asyncio.sleep(0.05)
            finally:
                await service.kill()
            await asyncio.to_thread(follow.thread.join, 30)
            assert follow.code == 0, follow.err.getvalue()
            printed = follow.printed()
            assert SECRET not in printed and printed.startswith(live)
            assert "push: " in printed and "clone: " in printed
            assert w.api.tokens["viewer"] not in printed

            # Read back: complete, every container's lines, masked; nothing unmasked at rest.
            read = w.api.ws("GET", f"/items/{ITEM}/log", "viewer")
            assert read.status == 200, read.body
            check_response("getItemLog", read)
            body = read.body
            assert body["complete"] is True and body["incomplete"] is False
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
            collect_delete(
                KubeJobs(w.cluster.url, w.cluster.namespace, token=lambda: w.cluster.token), job
            )
            assert w.cluster.names("job") == [] and w.cluster.names("pod") == []
            assert w.api.ws("GET", f"/items/{ITEM}/log", "viewer").body == body
            code, again = await asyncio.to_thread(run_logs, ITEM)
            assert code == 0 and again == printed

            # The item stopped (a decision), and its stop links to the dispatch's log.
            item = w.api.ws("GET", f"/items/{ITEM}", "viewer")
            stop = item.body["stop"]
            assert stop is not None and stop["phase"] == "building"
            assert stop["log"] == f"/v1/workspaces/{WS}/items/{ITEM}/log?dispatch={dispatch}"
            assert w.api.call("GET", stop["log"], "viewer").body == body

    asyncio.run(scenario())


def run_logs(item: str, *more: str) -> tuple[int, str]:
    out = io.StringIO()
    return cli.main(["logs", item, *more], stdout=out, stderr=io.StringIO()), out.getvalue()


# -- the collector against the Kubernetes fake and a migrated database -------------------------


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def connect(api: Api) -> Any:
    return lambda: psycopg.connect(api.conninfo)


def launched(cluster: FakeCluster, dispatch: int = 1) -> str:
    """The seeded item's Job of `dispatch`, as the launcher makes it."""
    name = job_name(WS, SEEDED, dispatch)
    config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
    labels = {ITEM_LABEL: item_label(WS, SEEDED), DISPATCH_LABEL: str(dispatch)}
    for secret in ("deploy-token", "model-api-key"):
        if ("secret", secret) not in cluster.objects:
            cluster.add_secret(secret, {"DEPLOY_TOKEN": "v", "MODEL_API_KEY": "v"})
    jobs = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    jobs.launch(manifest(name, LANE, config, 1800, labels), brief="{}", token=str, stamp="1")
    return name


def collector(api: Api, cluster: FakeCluster, stays: list[dict[str, Any]]) -> LogCollector:
    jobs = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
    return LogCollector(jobs=jobs, logs=JobLogs(connect(api)), stays=lambda: stays, mask=masked)


def lines(api: Api, dispatch: int = 1) -> list[str]:
    with api.db() as conn:
        return [line["text"] for line in read_log(conn, WS, SEEDED, dispatch, 0, 10_000).lines]


STAY = {"tenant": WS, "item": SEEDED, "dispatch": 1, "owner": "executor"}


@requires_postgres
def test_a_burst_larger_than_any_read_once_was_is_kept_whole(api: Api) -> None:
    """600 lines of 600 bytes (more than the 256 KiB a read once asked for) printed at once are
    kept whole and in order, each once, over passes that overlap."""
    with FakeCluster() as cluster:
        job = launched(cluster)
        burst = [f"{n:05d} " + "x" * 594 for n in range(600)]
        cluster.write(job, "agent", "".join(f"{line}\n" for line in burst))
        keeper = collector(api, cluster, [STAY])
        assert keeper.run_pass() == 600
        cluster.write(job, "agent", "after\n")
        assert keeper.run_pass() == 1 and keeper.run_pass() == 0
        assert lines(api) == [*burst, "after"]
        assert cluster.violations == []


@requires_postgres
def test_a_credential_over_two_lines_is_masked_whole_and_a_restart_reads_held_lines_again(
    api: Api,
) -> None:
    """A value on the line after its name, and a private key printed over reads, are held until
    their rest is printed, then masked as one; a collector that restarts in between (a new one)
    keeps no state and reads the held lines again from the pod."""
    with FakeCluster() as cluster:
        job = launched(cluster)
        cluster.write(job, "agent", "ready\nAPI_KEY=\n-----BEGIN RSA PRIVATE KEY-----\n")
        assert collector(api, cluster, [STAY]).run_pass() == 1  # "ready"; the rest held
        cluster.write(job, "agent", "MIIEowIBAAKCAQEA\n")
        assert collector(api, cluster, [STAY]).run_pass() == 0  # restarted: still held
        cluster.write(job, "agent", "-----END RSA PRIVATE KEY-----\nplainly done\n")
        assert collector(api, cluster, [STAY]).run_pass() > 0
        kept = "\n".join(lines(api))
        assert "MIIEow" not in kept and "BEGIN RSA" not in kept and "plainly done" in kept
        # The run (the name, its value: the key whole) masked as one record; others alone.
        assert lines(api) == ["ready", "API_KEY=\n***", "plainly done"]
        # A value on the next line: masked with its name, never kept bare.
        cluster.write(job, "agent", "password:\n")
        collector(api, cluster, [STAY]).run_pass()
        cluster.write(job, "agent", "hunter2hunter2\n")
        collector(api, cluster, [STAY]).run_pass()
        assert "hunter2" not in "\n".join(lines(api))


@requires_postgres
def test_a_log_whose_pod_is_gone_ends_incomplete_and_a_follower_says_so(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stay closes and the pod is gone before the Job's last lines were read: the log
    ends incomplete, the API says so, and `--follow` exits 3 with why."""
    with FakeCluster() as cluster:
        job = launched(cluster)
        cluster.write(job, "agent", "one\n")
        keeper = collector(api, cluster, [STAY])
        keeper.run_pass()
        cluster.write(job, "agent", "two, never read\n")
        cluster.fail(job, gone=True)  # the Job failed, and its pod is gone
        keeper = collector(api, cluster, [])  # the stay has closed
        keeper.run_pass()
        read = api.ws("GET", f"/items/{SEEDED}/log?dispatch=1", "viewer")
        assert read.status == 200 and read.body["incomplete"] is True
        assert read.body["complete"] is False and [x["text"] for x in read.body["lines"]] == ["one"]
        use_api(monkeypatch, api.base, api.tokens["viewer"])
        follow = Follow(SEEDED)
        follow.thread.join(30)
        assert follow.code == cli.INCOMPLETE and "ended incomplete" in follow.err.getvalue()
        assert "one" in follow.printed()


@requires_postgres
def test_a_failed_read_does_not_end_a_log_and_a_later_pass_ends_it_whole(api: Api) -> None:
    """A read the cluster refuses ends nothing; the next pass reads the last lines and ends it."""
    with FakeCluster() as cluster:
        job = launched(cluster)
        cluster.write(job, "agent", "last words\n")
        cluster.finish(job, '{"outcome":"built"}')
        cluster.refuse[("GET", "podlog")] = 500
        collector(api, cluster, [STAY]).run_pass()  # open while its stay was
        collector(api, cluster, []).run_pass()
        assert JobLogs(connect(api)).unfinished() == [(WS, SEEDED, 1)]
        del cluster.refuse[("GET", "podlog")]
        collector(api, cluster, []).run_pass()
        with api.db() as conn:
            assert read_log(conn, WS, SEEDED, 1).complete
        assert lines(api) == ["last words"]


@requires_postgres
def test_a_closed_complete_log_proves_its_job_was_collected_and_an_incomplete_one_does_not(
    api: Api,
) -> None:
    """R4 (SORTYARD-282): `JobLogs.collected` is the proof a sweep reads of a Job a current
    kernel cannot tell was collected (pre-gate, its pod gone). A log the collector ended complete
    with the Job drained proves it; one it ended incomplete (the pod was gone before its last
    lines were read), or never ended, or a Job not in it, does not."""
    logs = JobLogs(connect(api))
    with FakeCluster() as cluster:
        job = launched(cluster, 1)
        cluster.write(job, "agent", "done\n")
        cluster.finish(job, '{"outcome":"built"}')
        # Not proven while the log has not ended, however much was read.
        collector(api, cluster, [STAY]).run_pass()
        assert logs.collected(WS, SEEDED, 1, job) is False
        collector(api, cluster, []).run_pass()  # the stay closed: the log ends whole, Job drained
        with api.db() as conn:
            read = read_log(conn, WS, SEEDED, 1)
        assert read.complete and not read.incomplete
        assert logs.collected(WS, SEEDED, 1, job) is True
        # A Job that is not in this log's drained set is not proven by it.
        assert logs.collected(WS, SEEDED, 1, "sy-some-other-1") is False
        # A dispatch with no log row at all: no proof.
        assert logs.collected(WS, SEEDED, 99, job) is False

    with FakeCluster() as cluster:
        job = launched(cluster, 2)
        cluster.write(job, "agent", "one\n")
        collector(api, cluster, [{**STAY, "dispatch": 2}]).run_pass()
        cluster.write(job, "agent", "two, never read\n")
        cluster.fail(job, gone=True)  # the pod is gone with its last lines unread
        collector(api, cluster, []).run_pass()  # the stay closed: the log ends incomplete
        with api.db() as conn:
            assert read_log(conn, WS, SEEDED, 2).incomplete
        # Incomplete is no proof of collection: the Job is kept, never deleted on it (R4).
        assert logs.collected(WS, SEEDED, 2, job) is False


@requires_postgres
def test_reads_keep_each_line_once_end_at_the_cap_and_page(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads that overlap keep each line once (lines of one time counted); past the cap one
    marker line ends the log; a plain `sortyard logs` reads every page; a query parameter that
    is not a decimal whole number is refused."""
    t0 = datetime(2026, 12, 8, tzinfo=UTC)
    stamp = t0.strftime("%Y-%m-%dT%H:%M:%SZ")
    first, cursor = take(f"{stamp} one\n{stamp} two\n", None, final=False, mask=masked)
    assert [text for _, text in first] == ["one", "two"] and cursor == (t0, 2)
    again, after = take(
        f"{stamp} one\n{stamp} two\n{stamp} three\n", cursor, final=False, mask=masked
    )
    assert [text for _, text in again] == ["three"] and after == (t0, 3)
    assert take(f"{stamp} half", None, final=False, mask=masked) == ([], None)
    assert take(f"{stamp} half", None, final=True, mask=masked)[0] == [(t0, "half")]

    logs = JobLogs(connect(api), cap=40)
    keep = [(t0 + timedelta(seconds=n), f"line {n}") for n in range(8)]
    assert logs.keep(WS, SEEDED, 2, "j", "agent", None, keep, (t0, 1)) == 7  # 6 and the marker
    assert lines(api, 2)[-1] == LOG_TRUNCATED and logs.state(WS, SEEDED, 2).done
    with api.db() as conn:
        assert read_log(conn, WS, SEEDED, 2).lines[-1]["container"] == LOG_SELF
    # Kept only from the cursor it was read after: a second collector's copy keeps nothing.
    assert logs.keep(WS, SEEDED, 3, "j", "agent", None, keep[:1], (t0, 1)) == 1
    assert logs.keep(WS, SEEDED, 3, "j", "agent", None, keep[:1], (t0, 1)) == 0

    many = [(t0, f"n{n}") for n in range(1001)]
    JobLogs(connect(api)).keep(WS, SEEDED, 4, "j", "agent", None, many, (t0, 1001))
    use_api(monkeypatch, api.base, api.tokens["viewer"])
    code, printed = run_logs(SEEDED, "--dispatch", "4")
    assert code == 0 and printed.count("\n") == 1001

    for bad in ("%C2%B2", "-1", "1e3", "0x10", "9999999999", "+1"):
        reply = api.ws("GET", f"/items/{SEEDED}/log?after={bad}", "viewer")
        assert reply.status == 400, (bad, reply.status)
    assert api.ws("GET", f"/items/{SEEDED}/log?dispatch=0", "viewer").status == 400


def test_a_stop_link_encodes_its_segments() -> None:
    assert log_path("ws a", "A/1", 3) == "/v1/workspaces/ws%20a/items/A%2F1/log?dispatch=3"


def test_logs_refuses_usage_and_names_what_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without its settings the command says which to set (exit 2); a refusal exits 1."""
    for name in ("SORTYARD_URL", "SORTYARD_WORKSPACE", "SORTYARD_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    err = io.StringIO()
    assert cli.main(["logs", ITEM], stderr=err) == 2
    assert "SORTYARD_URL" in err.getvalue()
    use_api(monkeypatch, "http://127.0.0.1:9", "t0ken-value")  # nothing listens
    err = io.StringIO()
    assert cli.main(["logs", ITEM], stderr=err) == 1
    assert "t0ken-value" not in err.getvalue()


# -- a whole result kept apart from the log (sy-whole-result-kept-apart) -----------------------


ENDED = {"merged", "escalated", "withdrawn"}


async def _reviewed(tmp_path: pathlib.Path, review: str, check: Any, printed: Any = None) -> None:
    """An item admitted and driven through the real kernel service, worker entry point and log
    collector until it ends (Kubernetes and GitHub the strict fakes), its review Job answering
    as the scripted action `review` does, then `check(w, path)`; `printed(w, job, step, line,
    write)`, when given, stands in for the kubelet keeping each printed line (`write`)."""
    actions = {"build": "commit:feature.txt", "fix": "commit:fix.txt", "review": review}
    async with world(tmp_path, adopted=None, actions=actions) as w:
        if printed is not None:
            write = w._printed
            w._printed = lambda job, step, line: printed(w, job, step, line, write)  # type: ignore[method-assign]
        admitted = w.admit("ITEM-1", needs=["secret:MODEL_API_KEY"], title="Add feature")
        assert admitted.status == 201, admitted.body
        service = Service(w)
        try:
            await drive(w, service, lambda: w.states().get("ITEM-1") in ENDED, "ITEM-1 ended")
        finally:
            await service.kill()
        check(w, w.path("ITEM-1"))


def _after_three_megabytes(w: World, job: str, step: str, line: str, write: Any) -> None:
    """The review's push prints its full-result line after 3 MB of agent log: past the cap."""
    from sortyard.services import worker as entry

    if line.startswith(entry.FULL_MARKER):
        for n in range(6000):
            write(job, "agent", f"{n:05d} {'x' * 500}")
    write(job, step, line)


def _results_kept(w: World) -> list[dict[str, Any]]:
    with w.connect() as conn:
        rows = conn.execute("SELECT results FROM sortyard.job_log").fetchall()
    return [row[0] for row in rows]


@requires_postgres
def test_case_1_a_whole_result_after_three_megabytes_of_log_reaches_the_fix_whole(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1. A review whose whole result (60 findings, larger than the termination message)
    is printed after 3 MB of log, past the kept log's cap: the result is stored whole apart from
    the log and verified, its Job collected and released, and the fix is handed every finding
    whole; the item merges."""
    asyncio.run(_reviewed(tmp_path, "review-many", _case_1, _after_three_megabytes))


def _case_1(w: World, path: list[str]) -> None:
    from sortyard.services import worker as entry

    assert path[-1] == "merged", path
    reviewing = path.index("reviewing")
    assert path[reviewing + 1] == "fixing", path
    with w.connect() as conn:
        kept = [
            str(row[0])
            for row in conn.execute(
                "SELECT text FROM sortyard.job_log_line ORDER BY dispatch, seq"
            ).fetchall()
        ]
    assert LOG_TRUNCATED in kept  # the kept log was cut at its cap before the line
    assert not any(text.startswith(entry.FULL_MARKER) for text in kept)
    stored = [said for row in _results_kept(w) for said in row.values() if said.get("body")]
    assert stored, _results_kept(w)
    fixes = [b for b in w.ran if b["mode"] == "fix"]
    text = json.dumps(fixes[0])
    for n in range(60):
        assert f"many-{n:02d}" in text, n  # every finding reached the fix's brief
    assert text.count(("this needs a change. " * 15).strip()) >= 60  # whole texts


def _another_result(w: World, job: str, step: str, line: str, write: Any) -> None:
    """The review's full-result line is replaced by another result's: the digest the
    termination message names matches no line its pod printed."""
    from sortyard.services import worker as entry

    if line.startswith(entry.FULL_MARKER):
        found = [{"key": "other", "text": "x", "kind": "other"}]
        other = {"verdict": "findings", "findings": found}
        line = entry.FULL_MARKER + entry.full_line(other)
    write(job, step, line)


@requires_postgres
def test_case_2_a_digest_no_line_matches_goes_to_a_person(tmp_path: pathlib.Path) -> None:
    """CASE 2. The termination message names a digest no full-result line matches: the result
    is unavailable (kept as such, never partial), the review gives result-unreadable, the item
    goes to a person, and no fix round runs on part of it."""
    asyncio.run(_reviewed(tmp_path, "review-many", _case_2, _another_result))


def _case_2(w: World, path: list[str]) -> None:
    assert path[-1] == "escalated", path
    assert "fixing" not in path and "merged" not in path, path
    body = w.api.ws("GET", "/items/ITEM-1", "viewer").body
    assert body["stop"]["fired"]["outcome"] == "result-unreadable", body["stop"]
    with w.connect() as conn:
        row = conn.execute(
            "SELECT detail FROM sortyard.item_run WHERE item_id = 'ITEM-1' AND state = 'reviewing'"
        ).fetchone()
    assert row is not None
    assert "has no full-result line matching the digest" in json.dumps(row[0]), row[0]
    said = [said for kept in _results_kept(w) for said in kept.values()]
    assert said and all(s.get("body") is None for s in said), said  # unavailable, not partial


@requires_postgres
def test_case_3_a_small_result_in_the_termination_message_is_read_as_before(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 3. A review whose result fits the termination message: nothing is stored apart,
    and the item goes on from the message's result as before (its finding fixed, merged)."""
    asyncio.run(_reviewed(tmp_path, "review", _case_3))


def _case_3(w: World, path: list[str]) -> None:
    assert path[-1] == "merged" and "fixing" in path, path
    assert all(kept == {} for kept in _results_kept(w)), _results_kept(w)


def _review_result(findings: int, size: int) -> tuple[Any, str]:
    """A review result of `findings` findings of `size` characters each, as the worker entry
    point packs it: the result (its whole one beside it when cut) and its termination message."""
    from sortyard.services import worker as entry

    found = [
        {"key": f"whole-{n:02d}", "text": f"{n:02d} " + "z" * size, "kind": "other"}
        for n in range(findings)
    ]
    result = entry._verdict(json.dumps({"verdict": "findings", "findings": found}), "a" * 40)
    return entry._packed(result)


def _reader(keeper: LogCollector, whole: Any = None) -> Any:
    """The lane's reader of a review's result, given the dispatch's whole results as the kernel
    service wires them (sortyard.lane.runtime: the collector's `whole_result`)."""
    from sortyard.lane.worker import Launcher, Work

    return Launcher(
        jobs=None,  # type: ignore[arg-type]
        lookup=lambda tenant, item: Work(LANE, "walwarden/app", {}),
        tokens=lambda repository, permissions: "token",
        config=WorkerConfig(agents={"build": ["b"], "fix": ["f"], "review": ["r"]}),
        choose=lambda tenant, mode: ("codex", "", None),
        whole_result=whole or keeper.whole_result,
    )


REVIEW_STAY = {
    "tenant": WS,
    "item": SEEDED,
    "dispatch": 1,
    "owner": "reviewer",
    "state": "reviewing",
    "detail": {"outcomes": ["findings", "result-unreadable"]},
}


class _Refusing(JobLogs):
    """The dispatch's row refuses every whole result (full, or before migration 0056)."""

    def keep_result(self, *args: Any, **kwargs: Any) -> bool:
        return False


class _Unreachable:
    """A Kubernetes API that cannot be read now (a transient listing or log failure)."""

    def __getattr__(self, name: str) -> Any:
        def failed(*args: Any, **kwargs: Any) -> Any:
            raise OSError("the cluster could not be read")

        return failed


@requires_postgres
def test_a_job_whose_whole_result_was_not_kept_is_not_released_and_a_kept_one_needs_no_pod(
    api: Api,
) -> None:
    """A Job whose whole result the dispatch's row refuses is not collected: `final_read` keeps
    it (and the collector does not mark it read to its end), so it is never released with its
    result unkept (R4). Once kept, the result is read from the store first, even when the
    cluster cannot be read at all (R9), and only by the Job whose own pod named its digest."""
    from sortyard.kernel.item import WHOLE, WHOLE_BY_DIGEST
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    assert isinstance(result, entry.Whole)
    full = entry.FULL_MARKER + entry.full_line(result.whole)
    digest = json.loads(message)["full"]["sha256"]
    with FakeCluster() as cluster:
        jobs = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        job = launched(cluster)
        refusing = LogCollector(
            jobs=jobs, logs=_Refusing(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        for chunk in range(6):  # 3 MB: the log is cut at its cap before the line
            cluster.write(
                job, "agent", "".join(f"{chunk}-{n:05d} {'x' * 500}\n" for n in range(1000))
            )
            refusing.run_pass()
        cluster.write(job, "push", f"{full}\n")
        cluster.finish(job, message)
        refusing.run_pass()
        status = jobs.results(job)
        assert status is not None
        assert refusing.final_read(WS, SEEDED, 1, job, status) is False
        assert job not in JobLogs(connect(api)).state(WS, SEEDED, 1).drained
        keeper = collector(api, cluster, [{**REVIEW_STAY}])
        assert keeper.final_read(WS, SEEDED, 1, job, status) is True
        kept, body = JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest)
        assert kept and body == entry.canonical(result.whole)
        # Another Job of the dispatch asking by the same digest finds none: kept by its pod.
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, f"{job}-other", digest)[1] is None
        offline = LogCollector(
            jobs=_Unreachable(), logs=JobLogs(connect(api)), stays=lambda: [], mask=masked
        )
        reply = {"outcome": "findings", "detail": {"head": "a" * 40}}
        got = _reader(offline)._whole(REVIEW_STAY, job, message, reply)
        assert got["outcome"] == "findings", got
        assert got["detail"][WHOLE] == WHOLE_BY_DIGEST
        assert len(got["detail"]["findings"]) == 25


class _Blanking:
    """A Kubernetes API whose pod logs, once `armed`, give the first read whole and every later
    one with the push container's log replaced by `push` (an empty or truncated reply from the
    kubelet); `ghost`, when set, is a sibling pod of the Job naming the same digest whose log
    cannot be read at all."""

    def __init__(self, jobs: KubeJobs, push: str = "") -> None:
        self._jobs, self.push = jobs, push
        self.armed, self.reads = False, 0
        self.ghost: Any = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._jobs, name)

    def results(self, name: str) -> Any:
        status = self._jobs.results(name)
        if self.ghost is not None and status is not None:
            return dataclasses.replace(status, pods=(self.ghost, *status.pods))
        return status

    def logs(self, name: str, since: Any, limit: int, pod: str | None = None) -> Any:
        if self.ghost is not None and pod == self.ghost.name:
            raise OSError("the sibling pod's log could not be read")
        read = self._jobs.logs(name, since, limit, pod=pod)
        if not self.armed or read is None:
            return read
        self.reads += 1
        if self.reads > 1 and "push" in read:
            read = {**read, "push": self.push}
        return read


def _whole_case(api: Api, cluster: FakeCluster, *, capped: bool) -> tuple[str, str, str, Any]:
    """The seeded review's Job printing a whole result larger than its termination message
    after (`capped`) 3 MB of agent log, ended: its name, the digest named, the body, the result."""
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    assert isinstance(result, entry.Whole)
    full = entry.FULL_MARKER + entry.full_line(result.whole)
    job = launched(cluster)
    if capped:
        for chunk in range(6):
            cluster.write(
                job, "agent", "".join(f"{chunk}-{n:05d} {'x' * 500}\n" for n in range(1000))
            )
    cluster.write(job, "push", f"{full}\n")
    cluster.finish(job, message)
    return job, json.loads(message)["full"]["sha256"], entry.canonical(result.whole), message


@requires_postgres
def test_a_whole_result_the_final_read_saw_is_kept_though_a_later_read_comes_back_empty(
    api: Api,
) -> None:
    """The final read before release receives the matching full-result line past the log's
    cap; the read again from the pod's start comes back with an empty push log. The line the
    final read saw is kept whole, not recorded unavailable, before the Job is let go (R4)."""
    with FakeCluster() as cluster:
        jobs = _Blanking(KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token))
        keeper = LogCollector(
            jobs=jobs, logs=JobLogs(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        job = launched(cluster)
        for chunk in range(6):  # read while running: the kept log reaches its cap
            cluster.write(
                job, "agent", "".join(f"{chunk}-{n:05d} {'x' * 500}\n" for n in range(1000))
            )
            keeper.run_pass()
        _, digest, body, _ = _finish(cluster, job)
        assert JobLogs(connect(api)).state(WS, SEEDED, 1).truncated
        status = jobs.results(job)
        assert status is not None
        jobs.armed = True
        assert keeper.final_read(WS, SEEDED, 1, job, status) is True
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, body)
        # And an empty push log alone is never taken as a pod that printed no matching line.
        jobs.reads, jobs.push = 1, ""
        blank = LogCollector(jobs=jobs, logs=JobLogs(connect(api)), stays=lambda: [], mask=masked)
        assert blank._keep_pod_result(WS, SEEDED, 2, job, status.pods[0]) is False
        assert JobLogs(connect(api)).result(WS, SEEDED, 2, job, digest) == (False, None)


def _finish(cluster: FakeCluster, job: str) -> tuple[str, str, str, str]:
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    assert isinstance(result, entry.Whole)
    cluster.write(job, "push", f"{entry.FULL_MARKER}{entry.full_line(result.whole)}\n")
    cluster.finish(job, message)
    return job, json.loads(message)["full"]["sha256"], entry.canonical(result.whole), message


@requires_postgres
def test_a_result_kept_in_the_log_before_the_upgrade_is_kept_not_recorded_unavailable(
    api: Api,
) -> None:
    """A dispatch collected before 0056 kept its full-result line in its log only. Its pod's
    log now reads back without that line: the reader is given the result from the kept log,
    verified, and it is kept apart as such, never recorded unavailable (R9)."""
    with FakeCluster() as cluster:
        job, digest, body, _ = _whole_case(api, cluster, capped=False)
        before = LogCollector(  # collected as before 0056: nothing kept apart
            jobs=KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token),
            logs=_Refusing(connect(api)),
            stays=lambda: [REVIEW_STAY],
            mask=masked,
        )
        before.run_pass()
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (False, None)
        jobs = _Blanking(
            KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token),
            push="2026-12-21T00:00:00Z sortyard-worker: pushed\n",
        )
        jobs.armed, jobs.reads = True, 1  # every read of the push log lacks the line now
        after = LogCollector(jobs=jobs, logs=JobLogs(connect(api)), stays=lambda: [], mask=masked)
        assert after.whole_result(WS, SEEDED, 1, job, digest) == body
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, body)


@requires_postgres
def test_a_kept_result_is_returned_though_a_sibling_pods_log_cannot_be_read(api: Api) -> None:
    """The Job has two pods naming the same digest; one's log cannot be read now. The result
    the other's line gives is kept and returned, verified, not dropped for the failure (R9)."""
    from sortyard.lane.jobs import PodResult

    with FakeCluster() as cluster:
        job, digest, body, message = _whole_case(api, cluster, capped=True)
        jobs = _Blanking(KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token))
        jobs.ghost = PodResult(
            name=f"{job}-ghost", uid=None, version=None, messages={"push": message}, final=True
        )
        keeper = LogCollector(jobs=jobs, logs=JobLogs(connect(api)), stays=lambda: [], mask=masked)
        assert keeper.whole_result(WS, SEEDED, 1, job, digest) == body
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, body)


class _Refused:
    """A Kubernetes API whose first pod-log read refuses the agent container's log (the
    kubelet could not give it) while the push log comes back whole, and whose every later
    read gives the push log as only its termination summary."""

    SUMMARY = "2026-12-21T00:00:00Z sortyard-worker: pushed\n"

    def __init__(self, jobs: KubeJobs) -> None:
        self._jobs, self.reads = jobs, 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._jobs, name)

    def logs(self, name: str, since: Any, limit: int, pod: str | None = None) -> Any:
        read = self._jobs.logs(name, since, limit, pod=pod)
        if read is None:
            return read
        self.reads += 1
        if self.reads == 1:
            return {step: text for step, text in read.items() if step != "agent"}
        return {**read, "push": self.SUMMARY} if "push" in read else read


@requires_postgres
def test_a_whole_result_a_final_read_saw_is_kept_though_another_containers_log_was_refused(
    api: Api,
) -> None:
    """The final read before release gets the matching full-result line past the log's cap
    while the agent container's log is refused: the Job is not collected yet, but the verified
    body is kept at once. The next attempt reads every container, its push log now only the
    termination summary: the Job is collected with the body kept, never recorded unavailable,
    and the body is what the lane's reader is given (R4, R9)."""
    from sortyard.kernel.item import WHOLE, WHOLE_BY_DIGEST

    with FakeCluster() as cluster:
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        keeper = LogCollector(
            jobs=plain, logs=JobLogs(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        job = launched(cluster)
        for chunk in range(6):  # read while running: the kept log reaches its cap
            cluster.write(
                job, "agent", "".join(f"{chunk}-{n:05d} {'x' * 500}\n" for n in range(1000))
            )
            keeper.run_pass()
        _, digest, body, message = _finish(cluster, job)
        assert JobLogs(connect(api)).state(WS, SEEDED, 1).truncated
        status = plain.results(job)
        assert status is not None and "agent" in {*status.pods[0].exits, *status.pods[0].messages}
        refused = _Refused(plain)
        final = LogCollector(
            jobs=refused, logs=JobLogs(connect(api)), stays=lambda: [], mask=masked
        )
        assert final.final_read(WS, SEEDED, 1, job, status) is False  # agent's log refused
        assert job not in JobLogs(connect(api)).state(WS, SEEDED, 1).drained
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, body)
        assert final.final_read(WS, SEEDED, 1, job, status) is True  # only the summary now
        assert job in JobLogs(connect(api)).state(WS, SEEDED, 1).drained
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, body)
        # A later keep of the same pod as unavailable never writes over the kept body.
        source = f"{job}/{status.pods[0].name}"
        assert JobLogs(connect(api)).keep_result(WS, SEEDED, 1, source, digest, None)
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, body)
        reply = {"outcome": "findings", "detail": {"head": "a" * 40}}
        got = _reader(final)._whole(REVIEW_STAY, job, message, reply)
        assert got["outcome"] == "findings" and got["detail"][WHOLE] == WHOLE_BY_DIGEST, got


class _Gone:
    """A Kubernetes API in which the Job's pod that reported its result has dropped out of the
    listing and only `sibling`, a pod of the same Job, is left."""

    def __init__(self, jobs: KubeJobs, sibling: Any) -> None:
        self._jobs, self.sibling = jobs, sibling

    def __getattr__(self, name: str) -> Any:
        return getattr(self._jobs, name)

    def results(self, name: str) -> Any:
        status = self._jobs.results(name)
        return None if status is None else dataclasses.replace(status, pods=(self.sibling,))

    def logs(self, name: str, since: Any, limit: int, pod: str | None = None) -> Any:
        return None  # the sibling's log is gone too: only its kept record is left


@requires_postgres
def test_a_result_kept_only_in_the_log_is_read_though_a_sibling_pod_kept_another_digest(
    api: Api,
) -> None:
    """A dispatch collected before 0056 kept its full-result line only in its log. The pod
    that reported it has gone from the listing, and a sibling pod of the Job has a record kept
    apart for another digest: the lane's reader is still given the matching body, verified,
    from the kept log, not result-unreadable (R9)."""
    from sortyard.kernel.item import WHOLE, WHOLE_BY_DIGEST
    from sortyard.lane.jobs import PodResult
    from sortyard.lane.runtime import kept_whole_result
    from sortyard.services import worker as entry

    with FakeCluster() as cluster:
        job, digest, body, message = _whole_case(api, cluster, capped=False)
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        before = LogCollector(  # collected as before 0056: nothing kept apart
            jobs=plain, logs=_Refusing(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        before.run_pass()
        other, other_message = _review_result(3, 2000)
        other_digest = json.loads(other_message)["full"]["sha256"]
        sibling = f"{job}-sibling"
        assert JobLogs(connect(api)).keep_result(
            WS, SEEDED, 1, f"{job}/{sibling}", other_digest, entry.canonical(other.whole)
        )
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, None)
        pod = PodResult(
            name=sibling, uid=None, version=None, messages={"push": other_message}, final=True
        )
        after = LogCollector(
            jobs=_Gone(plain, pod), logs=JobLogs(connect(api)), stays=lambda: [], mask=masked
        )

        def whole(tenant: str, item: str, dispatch: int, job: str, digest: str) -> Any:
            return kept_whole_result(connect(api), after, tenant, item, dispatch, job, digest)

        assert whole(WS, SEEDED, 1, job, digest) == body
        reader = _reader(after, whole)  # as the lane runtime wires it
        reply = {"outcome": "findings", "detail": {"head": "a" * 40}}
        got = reader._whole(REVIEW_STAY, job, message, reply)
        assert got["outcome"] == "findings" and got["detail"][WHOLE] == WHOLE_BY_DIGEST, got
        assert len(got["detail"]["findings"]) == 25


@requires_postgres
@pytest.mark.parametrize("capped", [False, True])
def test_a_succeeded_jobs_result_is_read_from_its_live_pod_before_the_collector_has_run(
    api: Api, capped: bool
) -> None:
    """A succeeded Job's push termination message, naming its whole result's digest, is
    readable while another container's status is still missing (its pod is not final), and
    the background collector has not read it yet: nothing is kept apart and its kept log is
    empty. The lane's reader brings the kept log up to the live pod first, as before, and is
    given the matching body, verified, not result-unreadable (R9)."""
    from sortyard.kernel.item import WHOLE, WHOLE_BY_DIGEST
    from sortyard.lane.runtime import kept_whole_result

    with FakeCluster() as cluster:
        job, digest, body, message = _whole_case(api, cluster, capped=capped)
        with cluster._lock:  # the agent container's status has not been reported yet
            status = cluster._pod_of(job)["status"]
            status["containerStatuses"] = [
                made for made in status["containerStatuses"] if made["name"] != "agent"
            ]
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        read = plain.results(job)
        assert read is not None and not read.final and read.pods
        assert read.pods[0].messages.get("push") == message
        keeper = LogCollector(  # never run: the background collector has not reached the Job
            jobs=plain, logs=JobLogs(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (False, None)

        def whole(tenant: str, item: str, dispatch: int, job: str, digest: str) -> Any:
            return kept_whole_result(connect(api), keeper, tenant, item, dispatch, job, digest)

        reader = _reader(keeper, whole)  # as the lane runtime wires it
        reply = {"outcome": "findings", "detail": {"head": "a" * 40}}
        got = reader._whole(REVIEW_STAY, job, message, reply)
        assert got["outcome"] == "findings" and got["detail"][WHOLE] == WHOLE_BY_DIGEST, got
        assert len(got["detail"]["findings"]) == 25
        # Kept apart, verified, by the digest the pod named: no later read can lose it.
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, body)


@requires_postgres
def test_a_line_another_pod_printed_never_stands_for_a_pod_whose_own_line_mismatches(
    api: Api,
) -> None:
    """The review's Job names, in its own termination message, a digest its own full-result
    line does not match; a failover Job of the same dispatch printed a line with that digest
    without naming it. Collected as the kernel collects it and read as the lane runtime wires
    it, the review's pod is kept as printing no matching line, and the lane's reader gives
    result-unreadable (a person decides, R9), never the other pod's line."""
    from sortyard.lane.runtime import kept_whole_result
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    assert isinstance(result, entry.Whole)
    digest = json.loads(message)["full"]["sha256"]
    _, fitting = _review_result(1, 10)
    with FakeCluster() as cluster:
        job = launched(cluster)
        failover = f"{job}-f1"
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        labels = {ITEM_LABEL: item_label(WS, SEEDED), DISPATCH_LABEL: "1"}
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        plain.launch(
            manifest(failover, LANE, config, 1800, labels), brief="{}", token=str, stamp="1"
        )
        keeper = LogCollector(
            jobs=plain, logs=JobLogs(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        # The failover prints the line with the digest; its own message names none.
        cluster.write(failover, "push", f"{entry.FULL_MARKER}{entry.full_line(result.whole)}\n")
        cluster.finish(failover, fitting)
        keeper.run_pass()
        # The review's own pod prints another result's line and names the digest.
        other = {
            "verdict": "findings",
            "findings": [{"key": "other", "text": "x", "kind": "other"}],
        }
        cluster.write(job, "push", f"{entry.FULL_MARKER}{entry.full_line(other)}\n")
        cluster.finish(job, message)
        keeper.run_pass()
        keeper.run_pass()
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, None)

        def whole(tenant: str, item: str, dispatch: int, name: str, named: str) -> Any:
            return kept_whole_result(connect(api), keeper, tenant, item, dispatch, name, named)

        assert whole(WS, SEEDED, 1, job, digest) is None
        reader = _reader(keeper, whole)  # as the lane runtime wires it
        reply = {"outcome": "findings", "detail": {"head": "a" * 40}}
        got = reader._whole(REVIEW_STAY, job, message, reply)
        assert got["outcome"] == "result-unreadable", got


def _sibling_pod(w: World, job: str, line: str, named: bool) -> None:
    """An earlier pod of the same Job (it failed, its Job retried) whose push printed `line`,
    the whole result the review's own pod names; its termination message names that digest
    too when `named`, else none (only its line is in the dispatch's kept log)."""
    import copy
    import hashlib
    import time
    import uuid

    from sortyard.lane.worker import full_bodies

    with w.cluster._lock:
        mine = w.cluster._pod_of(job)
        pod = copy.deepcopy(mine)
        name = f"{mine['metadata']['name']}-before"
        pod["metadata"].update(name=name, uid=str(uuid.uuid4()))
        body = full_bodies([("push", line.rstrip("\n"))])[0]
        digest = hashlib.sha256(body.encode()).hexdigest()
        said = json.dumps({"full": {"sha256": digest, "findings": 60}}) if named else ""

        def ended(made: dict[str, Any]) -> dict[str, Any]:
            done: dict[str, Any] = {"exitCode": 1 if made["name"] == "push" else 0}
            if made["name"] == "push" and said:
                done["message"] = said
            return {
                "name": made["name"],
                "image": made["image"],
                "imageID": made["image"],
                "ready": False,
                "restartCount": 0,
                "state": {"terminated": {"reason": "Error", **done}},
            }

        pod["status"] = {
            "phase": "Failed",
            "initContainerStatuses": [ended(m) for m in pod["spec"].get("initContainers", ())],
            "containerStatuses": [ended(m) for m in pod["spec"]["containers"]],
        }
        w.cluster.objects[("pod", name)] = pod
        w.cluster.printed[(name, "push")] = [(time.time(), line.rstrip("\n") + "\n")]


def _mismatch_beside(named: bool) -> Any:
    """The review's own pod prints another result's full-result line (its message names the
    true digest); an earlier pod of the same Job printed the true one (`_sibling_pod`)."""

    def printed(w: World, job: str, step: str, line: str, write: Any) -> None:
        from sortyard.services import worker as entry

        if line.startswith(entry.FULL_MARKER) and step == "push":
            _sibling_pod(w, job, line, named)
        _another_result(w, job, step, line, write)

    return printed


@requires_postgres
@pytest.mark.parametrize("named", [True, False], ids=["sibling-named-it", "sibling-named-none"])
def test_case_2_a_line_another_pod_printed_never_stands_for_the_reporting_pods_mismatch(
    tmp_path: pathlib.Path, named: bool
) -> None:
    """CASE 2, across pods (review run 6 of #519, findings 3 and 4). The review's own pod names
    a digest its own full-result line does not match; an earlier pod of the same Job printed
    the line with that digest, naming it in its own message or not. Driven through the real
    kernel service, observer, worker entry point and collector: the reporting pod's mismatch is
    its answer, so the review gives result-unreadable and the item goes to a person, never a
    fix round on the sibling's line."""
    asyncio.run(_reviewed(tmp_path, "review-many", _case_2_across, _mismatch_beside(named)))


def _case_2_across(w: World, path: list[str]) -> None:
    assert path[-1] == "escalated", path
    assert "fixing" not in path and "merged" not in path, path
    assert not [b for b in w.ran if b["mode"] == "fix"]
    body = w.api.ws("GET", "/items/ITEM-1", "viewer").body
    assert body["stop"]["fired"]["outcome"] == "result-unreadable", body["stop"]
    said = [said for kept in _results_kept(w) for said in kept.values()]
    assert any(s.get("body") is None for s in said), said  # the reporting pod: unavailable


@requires_postgres
def test_a_reporting_pod_still_running_is_kept_unavailable_before_another_pods_line_is_read(
    api: Api,
) -> None:
    """The review's push container has ended, naming a digest its own line does not match,
    while another of its pod's containers still runs (the pod is not final); a failover Job of
    the dispatch printed the line with that digest. The collector keeps the reporting pod as
    unavailable the moment it reads it, so the lookup the lane runtime wires gives none (a
    person decides, R9), never the other pod's line."""
    from sortyard.lane.runtime import kept_whole_result
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    digest = json.loads(message)["full"]["sha256"]
    _, fitting = _review_result(1, 10)
    with FakeCluster() as cluster:
        job = launched(cluster)
        failover = f"{job}-f1"
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        labels = {ITEM_LABEL: item_label(WS, SEEDED), DISPATCH_LABEL: "1"}
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        plain.launch(
            manifest(failover, LANE, config, 1800, labels), brief="{}", token=str, stamp="1"
        )
        keeper = LogCollector(
            jobs=plain, logs=JobLogs(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        cluster.write(failover, "push", f"{entry.FULL_MARKER}{entry.full_line(result.whole)}\n")
        cluster.finish(failover, fitting)
        keeper.run_pass()
        other = {"verdict": "findings", "findings": [{"key": "o", "text": "x", "kind": "other"}]}
        cluster.write(job, "push", f"{entry.FULL_MARKER}{entry.full_line(other)}\n")
        cluster.finish(job, message, running=["agent"])
        keeper.run_pass()
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, None)
        got = kept_whole_result(connect(api), keeper, WS, SEEDED, 1, job, digest)
        assert got is None
        # Its pod ends, and a later read of its push log shows no full-result line (rotated
        # away): the unavailable record stands, never made good by the dispatch's kept log.
        import time

        status = plain.results(job)
        assert status is not None
        pod = status.pods[0].name
        cluster.printed[(pod, "push")] = [(time.time(), "done\n")]
        cluster.finish(job, message)
        keeper.run_pass()
        keeper.run_pass()
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, None)
        assert kept_whole_result(connect(api), keeper, WS, SEEDED, 1, job, digest) is None


class _OnceReadable:
    """A Kubernetes API whose log of the pod `pod` is read once, then cannot be read again (the
    kubelet refuses it, or the node is gone): every later read of it fails."""

    def __init__(self, jobs: KubeJobs) -> None:
        self._jobs = jobs
        self.pod: str | None = None
        self.reads = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._jobs, name)

    def logs(self, name: str, since: Any, limit: int, pod: str | None = None) -> Any:
        if self.pod is not None and pod == self.pod:
            self.reads += 1
            if self.reads > 1:
                raise OSError("the reporting pod's log could not be read again")
        return self._jobs.logs(name, since, limit, pod=pod)


@requires_postgres
def test_a_reporting_pods_mismatch_a_read_saw_reaches_a_person_though_its_log_is_not_read_again(
    api: Api,
) -> None:
    """Review run 6 of the kept-apart follow-up (findings 0 and 1). The review's push container
    has ended naming a digest its own full-result line does not match, while its pod is not
    final; a failover Job of the dispatch printed the line with that digest. The collector reads
    the reporting pod's mismatching line once, and its log cannot be read again after. That read
    is the pod's answer: it is kept unavailable, and the lane's reader, wired as the lane runtime
    wires it, gives result-unreadable (a person decides, R9), never the other pod's line."""
    from sortyard.lane.runtime import kept_whole_result
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    digest = json.loads(message)["full"]["sha256"]
    _, fitting = _review_result(1, 10)
    with FakeCluster() as cluster:
        job = launched(cluster)
        failover = f"{job}-f1"
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        labels = {ITEM_LABEL: item_label(WS, SEEDED), DISPATCH_LABEL: "1"}
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        plain.launch(
            manifest(failover, LANE, config, 1800, labels), brief="{}", token=str, stamp="1"
        )
        jobs = _OnceReadable(plain)
        keeper = LogCollector(
            jobs=jobs,
            logs=JobLogs(connect(api)),
            stays=lambda: [REVIEW_STAY],
            mask=masked,
        )
        cluster.write(failover, "push", f"{entry.FULL_MARKER}{entry.full_line(result.whole)}\n")
        cluster.finish(failover, fitting)
        keeper.run_pass()
        other = {"verdict": "findings", "findings": [{"key": "o", "text": "x", "kind": "other"}]}
        cluster.write(job, "push", f"{entry.FULL_MARKER}{entry.full_line(other)}\n")
        cluster.finish(job, message, running=["agent"])
        status = plain.results(job)
        assert status is not None
        jobs.pod = status.pods[0].name
        keeper.run_pass()
        assert jobs.reads >= 2  # its log was read once, and then refused
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, None)

        def whole(tenant: str, item: str, dispatch: int, name: str, named: str) -> Any:
            return kept_whole_result(connect(api), keeper, tenant, item, dispatch, name, named)

        reply = {"outcome": "findings", "detail": {"head": "a" * 40}}
        got = _reader(keeper, whole)._whole(REVIEW_STAY, job, message, reply)
        assert got["outcome"] == "result-unreadable", got


@requires_postgres
def test_a_lookup_takes_no_dispatch_line_for_a_listed_reporting_pod_with_nothing_kept(
    api: Api,
) -> None:
    """Review run 6 of the kept-apart follow-up (finding 1). A listed pod of the review's Job
    names the digest, but nothing is kept for it (the dispatch's row refuses it), while the
    dispatch's kept log holds a matching line a failover Job printed. The lookup the lane
    runtime wires takes that pod's own answer, never a line the dispatch's log holds (whose
    lines say no pod): the lane's reader gives result-unreadable (a person decides, R9)."""
    from sortyard.lane.runtime import kept_whole_result
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    _, fitting = _review_result(1, 10)
    digest = json.loads(message)["full"]["sha256"]
    with FakeCluster() as cluster:
        job = launched(cluster)
        failover = f"{job}-f1"
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        labels = {ITEM_LABEL: item_label(WS, SEEDED), DISPATCH_LABEL: "1"}
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        plain.launch(
            manifest(failover, LANE, config, 1800, labels), brief="{}", token=str, stamp="1"
        )
        keeper = LogCollector(
            jobs=plain, logs=_Refusing(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        cluster.write(failover, "push", f"{entry.FULL_MARKER}{entry.full_line(result.whole)}\n")
        cluster.finish(failover, fitting)
        other = {"verdict": "findings", "findings": [{"key": "o", "text": "x", "kind": "other"}]}
        cluster.write(job, "push", f"{entry.FULL_MARKER}{entry.full_line(other)}\n")
        cluster.finish(job, message)
        keeper.run_pass()
        keeper.run_pass()
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (False, None)

        def whole(tenant: str, item: str, dispatch: int, name: str, named: str) -> Any:
            return kept_whole_result(connect(api), keeper, tenant, item, dispatch, name, named)

        reply = {"outcome": "findings", "detail": {"head": "a" * 40}}
        got = _reader(keeper, whole)._whole(REVIEW_STAY, job, message, reply)
        assert got["outcome"] == "result-unreadable", got


def _sibling_kept_reporting_unread(w: World, job: str, step: str, line: str, write: Any) -> None:
    """An earlier pod of the review's Job printed the whole result and named its digest (its
    record is kept with that body); the review's own pod names the same digest but printed
    another result's line, and its log cannot be read (the kubelet refuses it) while the item
    is in review: nothing is kept for it when the lane looks the result up. Readable again
    once the review has ended, so its Job is collected (R4)."""
    from sortyard.services import worker as entry

    if line.startswith(entry.FULL_MARKER) and step == "push":
        _sibling_pod(w, job, line, True)
        with w.cluster._lock:
            mine = w.cluster._pod_of(job)["metadata"]["name"]
        w.cluster.unreadable = _WhileReviewing(w, {(mine, "push")})
    _another_result(w, job, step, line, write)


class _WhileReviewing(set[tuple[str, str]]):
    """Logs the kubelet refuses while the item ITEM-1 is in review, and gives after."""

    def __init__(self, w: World, held: set[tuple[str, str]]) -> None:
        super().__init__(held)
        self._w = w

    def __contains__(self, key: object) -> bool:
        return super().__contains__(key) and self._w.states().get("ITEM-1") == "reviewing"


@requires_postgres
def test_a_siblings_kept_body_never_stands_for_a_reporting_pod_not_kept_yet(
    tmp_path: pathlib.Path,
) -> None:
    """Review run 6 of the kept-apart follow-up (finding lookup-loses-reporting-pod). The
    review's own pod names the digest of its whole result, but its own record is not kept yet
    (its log cannot be read); an earlier pod of the same Job named that digest and kept a
    verified body. Driven through the real kernel service, observer, worker entry point and
    collector: the lookup answers only from the reporting pod's own record, so the review gives
    result-unreadable, the item API shows the escalation, and no fix round runs (R9)."""
    asyncio.run(_reviewed(tmp_path, "review-many", _case_2_unkept, _sibling_kept_reporting_unread))


def _case_2_unkept(w: World, path: list[str]) -> None:
    assert path[-1] == "escalated", path
    assert "fixing" not in path and "merged" not in path, path
    assert not [b for b in w.ran if b["mode"] == "fix"]
    body = w.api.ws("GET", "/items/ITEM-1", "viewer").body
    assert body["stop"]["fired"]["outcome"] == "result-unreadable", body["stop"]


class _SiblingFails:
    """A Kubernetes API whose log of the pod `pod` cannot be read (the kubelet refuses it)."""

    def __init__(self, jobs: KubeJobs, pod: str) -> None:
        self._jobs, self.pod, self.refused = jobs, pod, 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._jobs, name)

    def logs(self, name: str, since: Any, limit: int, pod: str | None = None) -> Any:
        if pod == self.pod:
            self.refused += 1
            raise OSError("the sibling pod's log could not be read")
        return self._jobs.logs(name, since, limit, pod=pod)


@requires_postgres
def test_a_reporting_pods_mismatch_is_kept_though_a_sibling_pods_read_fails_in_that_pass(
    api: Api,
) -> None:
    """Review run 6 of the kept-apart follow-up (finding collection-ignores-named-digest).
    The review's push container has ended naming a digest its own full-result line does not
    match, while its pod is not final; a failover Job of the dispatch printed the line with that
    digest; a sibling pod of the review's Job cannot have its log read. The pass that reads the
    reporting pod's mismatch keeps it unavailable though the sibling's read then fails; a later
    read of the reporting pod with no full-result line (rotated) never fills it from the
    dispatch's kept log. The lane's reader gives result-unreadable (a person decides, R9)."""
    import copy
    import time
    import uuid

    from sortyard.lane.runtime import kept_whole_result
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    digest = json.loads(message)["full"]["sha256"]
    _, fitting = _review_result(1, 10)
    with FakeCluster() as cluster:
        job = launched(cluster)
        failover = f"{job}-f1"
        config = WorkerConfig(agents={"build": ["a"], "fix": ["a"], "review": ["a"]})
        labels = {ITEM_LABEL: item_label(WS, SEEDED), DISPATCH_LABEL: "1"}
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        plain.launch(
            manifest(failover, LANE, config, 1800, labels), brief="{}", token=str, stamp="1"
        )
        cluster.write(failover, "push", f"{entry.FULL_MARKER}{entry.full_line(result.whole)}\n")
        cluster.finish(failover, fitting)
        other = {"verdict": "findings", "findings": [{"key": "o", "text": "x", "kind": "other"}]}
        cluster.write(job, "push", f"{entry.FULL_MARKER}{entry.full_line(other)}\n")
        cluster.finish(job, message, running=["agent"])
        with cluster._lock:  # a sibling pod of the review's Job, listed after it
            mine = cluster._pod_of(job)
            sibling = copy.deepcopy(mine)
            name = f"{mine['metadata']['name']}-z"
            sibling["metadata"].update(name=name, uid=str(uuid.uuid4()))
            cluster.objects[("pod", name)] = sibling
            cluster.printed[(name, "push")] = [(time.time(), "pushed\n")]
        status = plain.results(job)
        assert status is not None
        assert [p.name for p in status.pods][-1] == name, status.pods
        reporting = status.pods[0].name
        jobs = _SiblingFails(plain, name)
        keeper = LogCollector(
            jobs=jobs, logs=JobLogs(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        keeper.run_pass()  # the pass logs the sibling's failure and goes on
        assert jobs.refused >= 1
        assert JobLogs(connect(api)).result(WS, SEEDED, 1, job, digest) == (True, None)
        # Its pod ends, and a later read of its push log shows no full-result line (rotated).
        cluster.printed[(reporting, "push")] = [(time.time(), "done\n")]
        cluster.finish(job, message)
        keeper.run_pass()
        keeper.run_pass()

        def whole(tenant: str, item: str, dispatch: int, job: str, named: str) -> Any:
            return kept_whole_result(connect(api), keeper, tenant, item, dispatch, job, named)

        assert whole(WS, SEEDED, 1, job, digest) is None
        reply = {"outcome": "findings", "detail": {"head": "a" * 40}}
        got = _reader(keeper, whole)._whole(REVIEW_STAY, job, message, reply)
        assert got["outcome"] == "result-unreadable", got


@requires_postgres
def test_a_dispatch_line_never_replaces_an_unavailable_record_kept_during_the_read(
    api: Api,
) -> None:
    """Review run 6 of the kept-apart follow-up (finding collection-ignores-named-digest): the
    pre-0056 fallback found nothing kept for the pod before its read, but another collector
    kept it unavailable meanwhile (its own mismatching line). The fallback's write, a line the
    dispatch's log holds (whose lines say no pod), is refused under the row's lock: the
    unavailable record stands (a person decides, R9)."""
    import hashlib

    logs = JobLogs(connect(api))
    body = '{"outcome":"findings"}'
    digest = hashlib.sha256(body.encode()).hexdigest()
    source = "sy-job-1/sy-job-1-00001"
    assert logs.keep_result(WS, SEEDED, 1, source, digest, None)
    assert not logs.keep_result(WS, SEEDED, 1, source, digest, body, absent=True)
    assert logs.result(WS, SEEDED, 1, "sy-job-1", digest) == (True, None)
    assert logs.unavailable(WS, SEEDED, 1, "sy-job-1", digest)


def _add_pod(cluster: Any, job: str, suffix: str, phase: str, said: str, line: str) -> str:
    """A pod of the review's Job beside its own (a replica the Job retried): it ended in
    `phase`, its push message `said`, its push log `line`. Its name."""
    import copy
    import time
    import uuid

    with cluster._lock:
        mine = cluster._pod_of(job)
        pod = copy.deepcopy(mine)
        name = f"{mine['metadata']['name']}-{suffix}"
        pod["metadata"].update(name=name, uid=str(uuid.uuid4()))
        statuses = []
        for made in pod["spec"]["containers"]:
            done: dict[str, Any] = {"exitCode": 1 if phase == "Failed" else 0, "reason": "Error"}
            if made["name"] == "push":
                done["message"] = said
            statuses.append(
                {
                    "name": made["name"],
                    "image": made["image"],
                    "imageID": made["image"],
                    "ready": False,
                    "restartCount": 0,
                    "state": {"terminated": done},
                }
            )
        pod["status"] = {"phase": phase, "containerStatuses": statuses}
        cluster.objects[("pod", name)] = pod
        cluster.printed[(name, "push")] = [(time.time(), line)]
    return name


def _whole_reply(api: Api, keeper: LogCollector, jobs: Any, job: str) -> Any:
    """The review's reply as the lane reads it: the Job's status read fresh, its whole result
    looked up as the lane runtime wires the lookup."""
    from sortyard.lane.runtime import kept_whole_result

    def whole(
        tenant: str, item: str, dispatch: int, name: str, named: str, pods: Any = None
    ) -> Any:
        return kept_whole_result(connect(api), keeper, tenant, item, dispatch, name, named, pods)

    status = jobs.results(job)
    assert status is not None
    reply = {"outcome": "findings", "detail": {"head": "a" * 40}}
    return _reader(keeper, whole)._whole(REVIEW_STAY, job, status.message, reply, status)


@requires_postgres
def test_a_racing_dispatch_line_kept_for_the_reporting_pod_never_outlives_its_own_mismatch(
    api: Api,
) -> None:
    """Review run 6 of the source item, finding collection-ignores-named-digest. Another
    collector pass, seeing only a markerless summary of the reporting pod's push log, kept a
    line the dispatch's log holds under the reporting pod first. The pass that read the pod's
    own mismatching line then keeps it unavailable over that fallback; and a fallback whose
    line another pod kept as its own is never written for the reporting pod at all. Either
    way the lane gives result-unreadable (a person decides, R9)."""
    import hashlib

    from sortyard.lane.worker import full_bodies
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    digest = json.loads(message)["full"]["sha256"]
    with FakeCluster() as cluster:
        job = launched(cluster)
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        other = {"verdict": "findings", "findings": [{"key": "o", "text": "x", "kind": "other"}]}
        cluster.write(job, "push", f"{entry.FULL_MARKER}{entry.full_line(other)}\n")
        cluster.finish(job, message)
        status = plain.results(job)
        assert status is not None
        pod = status.pods[0].name
        logs = JobLogs(connect(api))
        body = full_bodies([("push", entry.FULL_MARKER + entry.full_line(result.whole))])[0]
        assert hashlib.sha256(body.encode()).hexdigest() == digest
        # The racing pass's fallback, committed first: a line from the dispatch's log.
        assert logs.keep_result(WS, SEEDED, 1, f"{job}/{pod}", digest, body, absent=True)
        keeper = LogCollector(jobs=plain, logs=logs, stays=lambda: [REVIEW_STAY], mask=masked)
        keeper.run_pass()
        assert logs.result(WS, SEEDED, 1, job, digest) == (True, None)
        assert _whole_reply(api, keeper, plain, job)["outcome"] == "result-unreadable"
        # A line another pod kept as its own is never written as the reporting pod's.
        logs.keep_result(WS, SEEDED, 2, f"{job}-f1/x", digest, body)
        assert not logs.keep_result(WS, SEEDED, 2, f"{job}/{pod}", digest, body, absent=True)
        assert logs.kept_result(WS, SEEDED, 2, f"{job}/{pod}") is None


@requires_postgres
def test_a_failed_replica_naming_the_digest_never_hides_the_selected_pods_verified_result(
    api: Api,
) -> None:
    """Review run 6 of the source item, finding failed-sibling-hides-selected-result. The
    Job's succeeded pod, whose report is its outcome, printed its whole result and kept it,
    verified; a failed replica of the Job names the same digest, its log cannot be read and
    nothing is kept for it. The lane reads the succeeded pod's complete findings."""
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    with FakeCluster() as cluster:
        job = launched(cluster)
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        cluster.write(job, "push", f"{entry.FULL_MARKER}{entry.full_line(result.whole)}\n")
        cluster.finish(job, message)
        failed = _add_pod(cluster, job, "f", "Failed", message, "pushed\n")
        status = plain.results(job)
        assert status is not None
        jobs = _SiblingFails(plain, failed)
        keeper = LogCollector(
            jobs=jobs, logs=JobLogs(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        keeper.run_pass()
        assert jobs.refused >= 1
        assert JobLogs(connect(api)).kept_result(WS, SEEDED, 1, f"{job}/{failed}") is None
        got = _whole_reply(api, keeper, jobs, job)
        assert got["outcome"] == "findings", got
        assert len(got["detail"]["findings"]) == 25


@requires_postgres
def test_a_result_kept_before_0056_is_read_though_the_reporting_pods_log_is_unavailable(
    api: Api,
) -> None:
    """Review run 6 of the source item, finding legacy-kept-result-lost. The dispatch was
    kept before migration 0056 (its line kept in the dispatch's log, nothing kept apart); its
    one reporting pod's push log cannot be read now. The lane reads the whole result from the
    dispatch's kept log, verified by its digest, as before 0056: its findings, not
    result-unreadable."""
    from sortyard.services import worker as entry

    result, message = _review_result(25, 2000)
    with FakeCluster() as cluster:
        job = launched(cluster)
        plain = KubeJobs(cluster.url, cluster.namespace, token=lambda: cluster.token)
        cluster.write(job, "push", f"{entry.FULL_MARKER}{entry.full_line(result.whole)}\n")
        cluster.finish(job, message)
        before = LogCollector(
            jobs=plain, logs=_Refusing(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        before.run_pass()  # its lines kept, as before 0056; nothing kept apart
        status = plain.results(job)
        assert status is not None
        pod = status.pods[0].name
        assert JobLogs(connect(api)).kept_result(WS, SEEDED, 1, f"{job}/{pod}") is None
        jobs = _SiblingFails(plain, pod)  # its push log is unavailable now
        keeper = LogCollector(
            jobs=jobs, logs=JobLogs(connect(api)), stays=lambda: [REVIEW_STAY], mask=masked
        )
        got = _whole_reply(api, keeper, jobs, job)
        assert got["outcome"] == "findings", got
        assert len(got["detail"]["findings"]) == 25
