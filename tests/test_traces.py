"""Acceptance (owner intent I123, the traces addendum): one trace per item, sent to SigNoz.

The user flow runs in the runtime harness (tests/runtime_harness.py) with tracing on: the API
service, the kernel service as its console script runs it, the engine, a fresh Postgres and the
real `sortyard-worker` entry point running each Job's three containers, against the strict
GitHub and Kubernetes fakes. The collector is the strict fake OTLP/HTTP collector
(tests/fake_otlp.py), held to the opentelemetry-proto definitions vendored in
tests/contracts/otlp/.

One item goes planning to merged; its scripted build agent reports its stats where the worker
says (and junk beside them, a credential included), and its review agent writes none: the
worker's own numbers (the measured duration, the seconds it was given) are on both. The
collector then holds one trace for the item: its root span is the workflow; each stay is a span
under it (planning, the queue, the build, CI, the review, the merge); each Job attempt is a
span under its stay, with its class, its harness, the stats and its outcome. getItem shows the
same trace id, and each Job's log carries it.
No attribute, and nothing else sent, holds a credential or any of the text the item carries.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sortyard import telemetry
from sortyard.lane import traces
from sortyard.lane import worker as lane_worker
from sortyard.lane.jobs import FAILED, SUCCEEDED, JobStatus
from sortyard.services import worker
from tests.api_harness import WS
from tests.fake_otlp import PROTO_ROOT, PROTOS, FakeCollector, Span, collecting
from tests.pg import requires_postgres
from tests.runtime_harness import DEADLINE, Service, World, drive, spec, world
from tests.worker_harness import TOKEN, agent_command, make_remote, run_worker

ITEM = "TRACE-1"
SECRET = "ghp_" + "Z9y8X7w6V5" * 4  # credential-shaped: a GitHub token by its prefix
BUILD_STATS = {
    "turns": 7,
    "tool_calls": 23,
    "compactions": 1,
    "peak_context_tokens": 91234,
    "input_tokens": 120000,
    "output_tokens": 8000,
    "cache_read_tokens": 40000,
    "max_turns": 40,
    "max_tool_calls": 200,
    # The agent's shell commands by class, never their text (lead direction 2026-12-08).
    "cmd_pytest_all_calls": 2,
    "cmd_pytest_all_seconds": 610,
    "cmd_pytest_files_calls": 5,
    "cmd_pytest_files_seconds": 95,
    "cmd_git_calls": 9,
    "cmd_git_seconds": 3,
    "cmd_pytest_all_failed": 1,
    "cmd_pytest_files_failed": 2,
}
# What a stats file may hold beside its numbers, none of which may leave the Job.
JUNK = {"note": SECRET, "cost_usd": 1.5, "cache_write_tokens": -1, "turns_left": 4}
# The shipped table plans the item before it takes a slot (G3): planning replaced preflight,
# and admitted, the queue for a slot, follows it.
HAPPY = ["planning", "admitted", "building", "checking", "reviewing", "merging", "merged"]


def providers(w: World) -> None:
    """The deployment runs each stage on a provider template (its defaults: build on claude
    opus, review on codex gpt-6.2-sol at high effort), each the scripted agent: the build
    reports its stats beside junk, the review writes none."""
    build = agent_command(w.root, f"stats:{json.dumps({**BUILD_STATS, **JUNK})}|commit:fix.txt")
    review = agent_command(w.root, "review", "review")  # no stats writer
    (w.root / "worker.toml").write_text(
        f'git-url = "{w.root.as_uri()}/{{repository}}.git"\n'
        f'[services]\ncluster-api = "{w.cluster.url}/healthz"\n'
        "[agents]\n"
        f"[providers.claude]\nargv = {json.dumps([*build, '--model', '{model}'])}\n"
        f"[providers.codex]\nargv = {json.dumps([*review, '-m', '{model}', '-c', '{effort}'])}\n"
        'effort-flag = "-c"\n'
    )


def by_sequence(spans: list[Span]) -> list[Span]:
    return sorted(spans, key=lambda s: int(s.attributes["sortyard.stay.sequence"]))


@requires_postgres
def test_one_item_is_one_trace_from_admitted_to_merged_with_its_jobs_stats(
    tmp_path: pathlib.Path,
) -> None:
    """The acceptance test: one item, admitted to merged with tracing on, is one trace whose
    spans nest workflow, stays, Job dispatches; the Job spans carry the harness and the agents'
    stats; getItem and the Job logs show the trace id; nothing sent holds a credential."""

    async def scenario() -> None:
        with collecting() as otlp:
            async with world(tmp_path, adopted=None) as w:
                providers(w)
                w.env["OTEL_EXPORTER_OTLP_ENDPOINT"] = otlp.url + "/"  # the SDK's /v1/traces
                body = spec(f"the widget counts to ten {SECRET}")
                admitted = w.admit(ITEM, title=f"Count to ten {SECRET}", spec=body)
                assert admitted.status == 201, admitted.body
                service = Service(w)
                try:
                    loop = asyncio.get_running_loop()
                    until = loop.time() + DEADLINE
                    while not (w.states()[ITEM] == "merged" and logs_complete(w)):
                        assert loop.time() < until, f"not merged with its logs: {w.states()}"
                        await service.run_pass()
                        await service.collect_pass()  # each Job's log is kept as it runs
                        await w.turn()
                finally:
                    await service.kill()  # its spans are sent before it stops
                assert w.path(ITEM) == HAPPY
                assert [brief["mode"] for brief in w.ran] == ["build", "review"]
                check_trace(w, otlp)

    asyncio.run(scenario())


def logs_complete(w: World) -> bool:
    with w.connect() as conn:
        row = conn.execute(
            "SELECT count(*) FILTER (WHERE complete_at IS NOT NULL), count(*)"
            " FROM sortyard.job_log WHERE item_id = %s",
            (ITEM,),
        ).fetchone()
    return row is not None and row[1] == 2 and row[0] == 2


def check_trace(w: World, otlp: FakeCollector) -> None:
    assert otlp.violations == []
    trace = telemetry.trace_id(WS, ITEM)
    ours = [span for span in otlp.spans if span.trace == trace]
    assert ours and len(ours) == len(otlp.spans)  # one item: one trace
    assert len({span.id for span in ours}) == len(ours)  # each span sent once
    assert {span.resource["service.name"] for span in ours} == {"sortyard-kernel"}

    # The workflow is the root.
    (root,) = [span for span in ours if span.parent is None]
    assert root.name == "sortyard.item"
    assert root.attributes["sortyard.item.merged"] is True
    assert root.attributes["sortyard.item.state"] == "merged"
    assert root.attributes["sortyard.workflow.name"] == "sortyard.item"
    assert isinstance(root.attributes["sortyard.workflow.table_version"], int)
    assert root.attributes["sortyard.item.kind"] == "change"
    assert root.attributes["sortyard.item.risk_tier"] == "medium"
    assert root.raw["status"] == {"code": telemetry.STATUS_OK}

    # Each stay is a span under it, in the order the item went: planning, the queue, the build,
    # CI, the review, the merge; each starts where the one before ended, inside the workflow.
    stays = by_sequence([span for span in ours if span.parent == root.id])
    assert [span.name for span in stays] == [f"stay {state}" for state in HAPPY[:-1]]
    assert [span.attributes["sortyard.stay.next"] for span in stays] == HAPPY[1:]
    ends = [int(span.raw["endTimeUnixNano"]) for span in stays]
    starts = [int(span.raw["startTimeUnixNano"]) for span in stays]
    assert starts[1:] == ends[:-1]
    assert int(root.raw["startTimeUnixNano"]) == starts[0]
    assert int(root.raw["endTimeUnixNano"]) == ends[-1]
    named = {span.attributes["sortyard.stay.state"]: span for span in stays}
    assert named["checking"].attributes["sortyard.stay.outcome"] == "green"
    assert named["merging"].attributes["sortyard.stay.outcome"] == "merged"
    # Whether the item merged is on each span sent with the root; one sent while the item ran
    # (I123, live spans) leaves it out. The root always says.
    live = sent_live(w)
    for span in ours:
        if span.id in live:
            assert "sortyard.item.merged" not in span.attributes, span.name
        else:
            assert span.attributes["sortyard.item.merged"] is True, span.name

    # Each Job dispatch is a span under its stay: the build under building, the review under
    # reviewing; nothing else has a child.
    jobs = [span for span in ours if span.parent not in (None, root.id)]
    assert sorted((span.name, span.parent) for span in jobs) == sorted(
        [("job build", named["building"].id), ("job review", named["reviewing"].id)]
    )
    build = next(span.attributes for span in jobs if span.name == "job build")
    review = next(span.attributes for span in jobs if span.name == "job review")
    for attributes in (build, review):  # the Job's class
        assert attributes["sortyard.workflow.name"] == "sortyard.item"
        assert (
            attributes["sortyard.workflow.table_version"]
            == (root.attributes["sortyard.workflow.table_version"])
        )
        assert attributes["sortyard.item.kind"] == "change"
        assert attributes["sortyard.item.risk_tier"] == "medium"
        assert attributes["sortyard.lane"] == "walwarden"
        limit = attributes["sortyard.harness.limit_seconds"]
        assert isinstance(limit, int) and limit > 0
        assert attributes["sortyard.harness.agent_seconds"] < limit
    # The harness each ran with, from its Job's own record.
    assert (build["sortyard.harness.provider"], build["sortyard.harness.model"]) == (
        "claude",
        "opus",
    )
    assert "sortyard.harness.effort" not in build  # the build's stage sets none
    assert (
        review["sortyard.harness.provider"],
        review["sortyard.harness.model"],
        review["sortyard.harness.effort"],
    ) == ("codex", "gpt-6.2-sol", "high")
    # What happened, as each agent reported it, and the worker's own measure of its run; what
    # an agent did not report is left out.
    reported = {k: v for k, v in build.items() if k.startswith("sortyard.agent.")}
    assert reported.pop("sortyard.agent.duration_ms") >= 0
    assert reported == {
        f"sortyard.agent.{k}": v for k, v in BUILD_STATS.items() if not k.startswith("max_")
    }
    assert (build["sortyard.harness.max_turns"], build["sortyard.harness.max_tool_calls"]) == (
        40,
        200,
    )
    # With no writer, the worker's own numbers are there all the same.
    assert [k for k in review if k.startswith("sortyard.agent.")] == ["sortyard.agent.duration_ms"]
    assert 0 < review["sortyard.harness.agent_seconds"] <= worker_seconds(review)
    assert "sortyard.harness.max_turns" not in review
    # How each ended.
    assert build["sortyard.job.outcome"] == "built" and review["sortyard.job.outcome"] == "approved"
    assert "sortyard.job.findings_raised" not in review  # an approval raises none
    assert build["sortyard.job.attempt"] == review["sortyard.job.attempt"] == 0

    # getItem shows the trace; each Job's log carries it.
    item = w.api.ws("GET", f"/items/{ITEM}", "viewer")
    assert item.status == 200 and item.body["trace_id"] == trace
    for span in jobs:
        dispatch = span.attributes["sortyard.job.dispatch"]
        read = w.api.ws("GET", f"/items/{ITEM}/log?dispatch={dispatch}", "viewer")
        assert read.status == 200, read.body
        said = [line["text"] for line in read.body["lines"] if line["container"] == "clone"]
        assert f"sortyard-worker: trace_id={trace} span_id={span.id}" in said
        assert read.body["trace_id"] == trace  # kept on the log itself
        # The kept log masks credentials, never the counts of model tokens in the push line
        # (lead direction 2026-12-08 9:50 PM ET: the stats were `***` there).
        if span.name == "job build":
            pushed = [line["text"] for line in read.body["lines"] if line["container"] == "push"]
            assert any('"input_tokens":120000' in text for text in pushed), pushed
            assert any('"peak_context_tokens":91234' in text for text in pushed), pushed
            assert all('_tokens":***' not in text for text in pushed), pushed

    # Names, numbers and flags only: no credential, and none of the item's text, was sent.
    sent = otlp.sent()
    for hidden in (SECRET, "the-lane-secret-value", TOKEN, *w.fake.minted()):
        assert hidden not in sent
    assert "Count to ten" not in sent and "widget" not in sent
    for span in ours:
        for value in span.attributes.values():
            assert not isinstance(value, str) or telemetry.is_name(value), value


def sent_live(w: World, item: str = ITEM) -> set[str]:
    """The span ids sent before the item's root: its parts marked before its trace was."""
    with w.connect() as conn:
        rows = conn.execute(
            "SELECT p.part FROM sortyard.trace_part_sent AS p JOIN sortyard.trace_sent AS t"
            " ON (t.workspace_id, t.item_id) = (p.workspace_id, p.item_id)"
            " WHERE p.item_id = %s AND p.sent_at < t.sent_at",
            (item,),
        ).fetchall()
    live = set()
    for (part,) in rows:
        kind, *numbers = part.split(":")
        live.add(telemetry.span_id(WS, item, kind, *(int(n) for n in numbers)))
    return live


def worker_seconds(attributes: dict[str, Any]) -> int:
    """The seconds the launcher gave the agent: `agent_seconds` of the Job's deadline."""
    return lane_worker.agent_seconds(int(attributes["sortyard.harness.limit_seconds"]))


@requires_postgres
def test_a_job_withdrawn_mid_build_is_still_a_span_of_the_trace(tmp_path: pathlib.Path) -> None:
    """A build Job still running when its item is withdrawn is deleted with the item; its span
    is sent all the same, ended where the stay was, outcome withdrawn, and nothing merged."""

    async def scenario() -> None:
        with collecting() as otlp:
            async with world(tmp_path, adopted=None) as w:
                w.env["OTEL_EXPORTER_OTLP_ENDPOINT"] = otlp.url
                w.held.add(ITEM)  # the pod does not run its worker
                assert w.admit(ITEM).status == 201
                service = Service(w)
                try:
                    await drive(w, service, lambda: bool(w.cluster.names("job")), "the build")
                    body = {"answer": "withdraw", "reason": "the lane moves back"}
                    asked = w.api.ws("POST", f"/items/{ITEM}/requests", "operator", body)
                    assert asked.status in (200, 201, 202), asked.body
                    await drive(w, service, lambda: w.states()[ITEM] == "withdrawn", "withdrawn")
                finally:
                    await service.kill()
                assert otlp.violations == []
                (root,) = [span for span in otlp.spans if span.parent is None]
                assert root.attributes["sortyard.item.merged"] is False
                assert root.raw["status"] == {"code": telemetry.STATUS_ERROR}
                (job,) = [span for span in otlp.spans if span.name.startswith("job ")]
                building = next(s for s in otlp.spans if s.name == "stay building")
                assert (job.name, job.parent) == ("job build", building.id)
                assert job.attributes["sortyard.job.outcome"] == "withdrawn"
                assert job.attributes["sortyard.item.merged"] is False
                assert int(job.raw["endTimeUnixNano"]) == int(building.raw["endTimeUnixNano"])

    asyncio.run(scenario())


@requires_postgres
def test_each_finished_stay_and_job_is_sent_while_its_item_still_runs(
    tmp_path: pathlib.Path,
) -> None:
    """Lead decision 2026-12-08 (I123): SigNoz shows every finished stay and Job, with its
    counts, while the item still runs. With the item held in review (the observer not let
    pass), the collector receives the stays it left and the build Job with its stats, from the
    kernel's own export loop, and no root; once it has merged, the root and the rest follow,
    each span once, and only those sent with the root say whether it merged."""

    async def scenario() -> None:
        with collecting() as otlp:
            async with world(tmp_path, adopted=None) as w:
                providers(w)
                w.env["OTEL_EXPORTER_OTLP_ENDPOINT"] = otlp.url + "/"
                w.env["SORTYARD_OBSERVER_INTERVAL_SECONDS"] = "0.2"  # the export loop's pace
                assert w.admit(ITEM).status == 201
                service = Service(w)
                try:
                    await drive(w, service, lambda: w.states()[ITEM] == "reviewing", "review")
                    left = {f"stay {state}" for state in HAPPY[: HAPPY.index("reviewing")]}
                    loop = asyncio.get_running_loop()
                    until = loop.time() + 30  # the export loop, then the tracer's own send
                    while not left | {"job build"} <= {span.name for span in otlp.spans}:
                        assert loop.time() < until, [span.name for span in otlp.spans]
                        await asyncio.sleep(0.1)
                    assert w.states()[ITEM] == "reviewing"  # still running
                    before = {span.id: span for span in otlp.spans}
                    assert all(span.name != "sortyard.item" for span in before.values())
                    (build,) = [s for s in before.values() if s.name == "job build"]
                    assert "sortyard.item.merged" not in build.attributes
                    for key in ("turns", "tool_calls", "compactions"):
                        assert build.attributes[f"sortyard.agent.{key}"] == BUILD_STATS[key]
                    building = next(s for s in before.values() if s.name == "stay building")
                    assert build.parent == building.id
                    await drive(w, service, lambda: w.states()[ITEM] == "merged", "merged")
                finally:
                    await service.kill()  # its last pass, then its spans are flushed
                assert otlp.violations == []
                ids_sent = [span.id for span in otlp.spans]
                assert len(ids_sent) == len(set(ids_sent))  # each span sent once
                assert sorted(span.name for span in otlp.spans) == sorted(
                    ["sortyard.item", "job build", "job review"]
                    + [f"stay {state}" for state in HAPPY[:-1]]
                )
                live = sent_live(w)  # those it sent before the root, the ones seen above too
                assert set(before) <= live
                for span in otlp.spans:
                    if span.id in live:
                        assert "sortyard.item.merged" not in span.attributes, span.name
                    else:  # sent with the root
                        assert span.attributes["sortyard.item.merged"] is True, span.name

    asyncio.run(scenario())


class Recorded:
    """The exporter's `Spans`, kept as handed over: (name, span id, parent, attributes)."""

    def __init__(self) -> None:
        self.spans: list[tuple[str, str, str | None, dict[str, Any]]] = []

    def span(self, name: str, *, span: str, parent: str | None = None, **more: Any) -> None:
        self.spans.append((name, span, parent, dict(more["attributes"])))


def test_a_job_that_ended_in_the_stay_the_item_is_in_goes_under_that_stay() -> None:
    """A Job seen to end before its item leaves the stay is sent then, under that stay (not
    the root); a Job whose stay was not read yet waits, so it is never sent without it."""
    t0 = datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
    runs = [
        (1, "planning", "active", "planner", None, t0, None, None, None),
        (2, "building", "active", "lane", 2, t0 + timedelta(minutes=1), "outcome", None, None),
    ]
    jobs = [
        (2, 0, t0, {"mode": "build"}, t0 + timedelta(minutes=5), "built", {"stats": {"turns": 3}}),
        (3, 0, t0, {"mode": "review"}, t0 + timedelta(minutes=6), "approved", {}),
    ]
    recorded = Recorded()
    exporter = traces.TraceExporter(recorded, connect=None)  # type: ignore[arg-type]
    parts = exporter._parts(runs, jobs, ended=False)
    assert parts == {"stay:1", "job:2:0"}
    facts = ("medium", "walwarden", False, None, None)
    exporter._spans(WS, ITEM, facts, runs, jobs, False, parts)
    named = {name: (parent, attributes) for name, _, parent, attributes in recorded.spans}
    assert set(named) == {"stay planning", "job build"}
    assert named["job build"][0] == telemetry.span_id(WS, ITEM, "stay", 2)
    assert named["job build"][1]["sortyard.agent.turns"] == 3
    assert all("sortyard.item.merged" not in a for *_, a in recorded.spans)


def test_a_job_attempt_ends_typed_from_its_own_result() -> None:
    """What a Job attempt ended with is read off the worker's result before any policy: a
    timeout the worker or Kubernetes typed, the findings a review or a verify round raised (a
    verify round's new ones only) and those a fix answered, and its stats' numbers."""
    head = "a" * 40

    def end(result: Any, phase: str = SUCCEEDED, reason: str = "") -> tuple[str, Any]:
        return traces.job_end(JobStatus(phase, json.dumps(result), {}, reason))

    assert end({"outcome": "failed", "reason": "stopped", "timeout": True})[0] == "timed-out"
    assert end({"outcome": "failed", "reason": "exited 3"})[0] == "failed"
    assert end({}, FAILED, "DeadlineExceeded")[0] == "timed-out"
    assert end({}, FAILED, "BackoffLimitExceeded")[0] == "failed"
    findings = [{"key": "a", "text": "x"}, {"key": "b", "text": "y", "repository": "o/other"}]
    raised = {"outcome": "findings", "head": head, "findings": findings, "dropped": 1}
    assert end(raised) == ("findings", {"findings_raised": 3, "stats": {}})
    verify = {"outcome": "findings", "head": head, "fixed": {"a": False}, "new": [{"key": "c"}]}
    assert end(verify)[1]["findings_raised"] == 1  # the recorded one is not raised again
    fixed = {"outcome": "fixed", "head": head, "answers": {"codes": "f,-,d"}, "stats": {"turns": 4}}
    assert end(fixed) == ("fixed", {"findings_answered": 2, "stats": {"turns": 4}})
    assert end({"outcome": "Free text!"})[0] == "failed"
    # Each attempt of a dispatch is its own span: the first Job, then each failover.
    first = lane_worker.job_name(WS, ITEM, 3)
    assert [lane_worker.attempt_of(n, first) for n in (first, f"{first}-f1", f"{first}-f2")] == [
        0,
        1,
        2,
    ]
    assert telemetry.span_id(WS, ITEM, "job", 3, 0) != telemetry.span_id(WS, ITEM, "job", 3, 1)


def test_the_fake_collector_is_held_to_the_otlp_definitions() -> None:
    """The fake reads its shapes from the vendored .proto files: it takes the official
    example and refuses what OTLP's JSON encoding does not allow."""
    example = json.loads((PROTO_ROOT / "examples" / "trace.json").read_text())
    assert PROTOS.check(example) == []
    span = example["resourceSpans"][0]["scopeSpans"][0]["spans"][0]

    def broken(**changed: Any) -> list[str]:
        doc = json.loads(json.dumps(example))
        doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0] = {**span, **changed}
        return PROTOS.check(doc)

    assert broken(traceId="W4791/mYA4EDSabYzgT/GDA==")  # base64, not hex
    assert broken(spanId="EEE19B7EC3C1B1")  # 7 bytes
    assert broken(kind="SPAN_KIND_SERVER")  # an enum by name
    assert broken(kind=9)  # no such kind
    assert broken(trace_id=span["traceId"])  # the proto name, not lowerCamelCase
    assert broken(startTimeUnixNano="soon")
    assert broken(name=None)
    assert broken(attributes=[{"key": "a", "value": {"stringValue": "x", "intValue": "1"}}])
    assert broken(status={"code": 1}) == []
    assert broken(parentSpanId="") == []


def test_an_attribute_is_a_name_a_number_or_a_flag() -> None:
    """Prose, log text and anything the one redaction would mask never become an attribute."""
    assert telemetry.attribute("k", "gpt-6.2-sol") == {
        "key": "k",
        "value": {"stringValue": "gpt-6.2-sol"},
    }
    assert telemetry.attribute("k", 3) == {"key": "k", "value": {"intValue": "3"}}
    assert telemetry.attribute("k", True) == {"key": "k", "value": {"boolValue": True}}
    refusals: list[Any] = [SECRET, "the widget counts to ten", "a\nb", "x" * 129, "", None, [1]]
    for refused in refusals:
        assert telemetry.attribute("k", refused) is None, refused
    assert telemetry.attribute("k", float("nan")) is None
    # The ids are fixed by what they stand for, and well formed.
    trace = telemetry.trace_id(WS, ITEM)
    assert trace == telemetry.trace_id(WS, ITEM) != telemetry.trace_id(WS, "TRACE-2")
    assert len(trace) == 32 and len(telemetry.span_id(WS, ITEM, "job", 3)) == 16
    assert telemetry.span_id(WS, ITEM, "job", 3) != telemetry.span_id(WS, ITEM, "stay", 3)


def test_a_batch_the_collector_never_takes_is_retried_a_bounded_number_of_times(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CASE X (lead, 2026-12-20): an exporter's retries are bounded. A batch the collector has
    refused `RETRIES` sends in a row is dropped, counted and logged, and the next send has
    nothing left to retry; one the collector takes before then is sent whole."""
    now = datetime.now(UTC)
    with collecting() as otlp:
        otlp.refusing = True
        down = telemetry.Tracer("t", otlp.url + "/v1/traces", interval=3600)
        for n in range(2):
            down.span(
                "stay building",
                trace=telemetry.trace_id(WS, ITEM),
                span=telemetry.span_id(WS, ITEM, "stay", n),
                start=now,
                end=now,
                attributes={},
            )
        for _ in range(telemetry.RETRIES - 1):
            down.flush()
        assert (down.failed, down.dropped) == (telemetry.RETRIES - 1, 0)  # still kept
        down.flush()
        assert (down.failed, down.dropped, down.exported) == (telemetry.RETRIES, 2, 0)
        assert f"failed {telemetry.RETRIES} times in a row: 2 spans dropped" in caplog.text
        otlp.refusing = False
        down.flush()  # nothing is left to send again
        assert (down.failed, down.exported, otlp.spans) == (telemetry.RETRIES, 0, [])
        assert down.close() == 0


_SILENT_COLLECTOR_PROCESS = """
import logging, socket, sys, threading, time
from datetime import UTC, datetime
from sortyard import telemetry
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(message)s")
silent = socket.socket()  # takes a connection and never answers: every send hangs
silent.bind(("127.0.0.1", 0))
silent.listen(64)
url = f"http://127.0.0.1:{silent.getsockname()[1]}"
tracer = telemetry.Tracer("t", url + "/v1/traces")
meter = telemetry.Meter("t", url + "/v1/metrics")
now = datetime.now(UTC)
for n in range(3):
    tracer.span("s", trace="ab" * 16, span=f"{n:016x}", start=now, end=now, attributes={})
meter.add("sortyard.items", 2, unit="1", attributes={})
threading.Thread(target=tracer.flush, daemon=True).start()  # a send under way at exit
time.sleep(0.5)
print(f"shutdown {time.monotonic()}", flush=True)
"""


def test_a_process_that_used_the_exporter_exits_within_seconds_and_logs_what_it_dropped(
    tmp_path: pathlib.Path,
) -> None:
    """CASE X (lead, 2026-12-20): with a collector that never answers, a process that queued
    spans and points, one send still under way, exits within a few seconds of the end of its
    work, and its log says how many spans and points it dropped."""
    script = tmp_path / "exits.py"
    script.write_text(_SILENT_COLLECTOR_PROCESS)
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=60, check=False
    )
    ended = time.monotonic()
    assert done.returncode == 0, done.stderr
    shutdown = float(done.stdout.split()[-1])
    assert ended - shutdown < telemetry.SHUTDOWN + 4.0, (ended - started, done.stderr)
    assert "trace export to http://127.0.0.1" in done.stderr
    assert "3 spans not sent, dropped" in done.stderr, done.stderr
    assert "1 points not sent, dropped" in done.stderr, done.stderr


def test_an_export_that_fails_never_reaches_the_kernel_and_is_sent_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A collector that is down, or no collector at all: queueing a span returns at once, a send
    raises nothing, and the log names the host only. The spans a failed send held stay queued
    and the next send delivers them once the collector takes them (an item's spans are queued
    once, so a failure must not lose them: pegasus 12-08, 13:19Z to 14:46Z); only a full outbox
    drops spans, the oldest first."""
    now = datetime.now(UTC)

    def queue(tracer: telemetry.Tracer, count: int, first: int = 0) -> None:
        for n in range(first, first + count):
            started = time.monotonic()
            tracer.span(
                "stay building",
                trace=telemetry.trace_id(WS, ITEM),
                span=telemetry.span_id(WS, ITEM, "stay", n),
                start=now,
                end=now + timedelta(seconds=1),
                attributes={"sortyard.stay.state": "building"},
            )
            assert time.monotonic() - started < 0.5

    with collecting() as otlp:
        otlp.refusing = True
        down = telemetry.Tracer("t", otlp.url + "/v1/traces?key=hidden", interval=3600, outbox=3)
        queue(down, 5)  # past the outbox: the oldest two are dropped
        down.flush()
        down.flush()  # refused twice: kept both times, nothing more dropped
        assert (down.dropped, down.exported, down.failed) == (2, 0, 2)
        otlp.refusing = False
        down.flush()  # the collector is back: the three kept spans arrive
        assert (down.exported, len(otlp.spans)) == (3, 3) and otlp.violations == []
        otlp.refusing = True
        queue(down, 3, first=10)
        down.flush()
        queue(down, 1, first=13)  # the outbox is full of kept spans: the oldest (10) goes
        assert down.dropped == 3
        otlp.refusing = False
        down.flush()
        assert (down.exported, len(otlp.spans)) == (6, 6) and otlp.violations == []
        # Kept in order: the requeued batch stays oldest first, so the overflow dropped 10.
        last = [span.raw["spanId"] for span in otlp.spans[3:]]
        assert last == [telemetry.span_id(WS, ITEM, "stay", n) for n in (11, 12, 13)]
    gone = telemetry.Tracer("t", "http://127.0.0.1:9/v1/traces", interval=3600)
    queue(gone, 1)
    finished = threading.Event()

    def send() -> None:
        gone.flush()
        finished.set()

    threading.Thread(target=send, daemon=True).start()
    assert finished.wait(30) and (gone.failed, gone.dropped, gone.exported) == (1, 0, 0)
    assert "hidden" not in caplog.text


def test_the_worker_reports_the_agents_stats_and_its_logs_name_the_trace(
    tmp_path: pathlib.Path,
) -> None:
    """The agent writes its stats where `SORTYARD_STATS_FILE` says: the result carries the
    numbers named in the contract, and nothing else of the file; a failed result carries them
    too; the clone container's first line names the trace; the agent gets TRACEPARENT."""
    bare = make_remote(tmp_path)
    trace = {"trace_id": "ab" * 16, "span_id": "cd" * 8}

    def brief(action: str, mode: str = "build") -> dict[str, Any]:
        return {
            "version": 1,
            "mode": mode,
            "tenant": WS,
            "item": ITEM,
            "dispatch": 3,
            "repository": "walwarden/app",
            "clone_url": bare.as_uri(),
            "base": "main",
            "branch": f"sortyard/{ITEM}",
            "spec": spec(),
            "agent": agent_command(tmp_path, action),
            "limit_seconds": 600,
            "agent_seconds": 300,
            "trace": trace,
            "text": "build it",
        }

    stats = {**BUILD_STATS, **JUNK}
    printed: list[tuple[str, str]] = []
    status, text = run_worker(
        tmp_path / "job-1",
        brief(f"stats:{json.dumps(stats)}|commit:fix.txt"),
        forward=lambda step, line: printed.append((step, line)),
        stats=True,
    )
    result = json.loads(text)
    assert status == 0 and result["outcome"] == "built"
    own = {k: result["stats"].pop(k) for k in ("duration_ms", "agent_seconds")}
    assert result["stats"] == BUILD_STATS  # the junk is gone
    assert own["duration_ms"] >= 0 and 0 < own["agent_seconds"] <= 300  # the worker's own
    # The clone's first line after its start marker (sy-launch-path-hardening) names the trace.
    first = next(
        line
        for step, line in printed
        if step == "clone" and not line.startswith("sortyard-worker: start ")
    )
    assert first.strip() == f"sortyard-worker: trace_id={'ab' * 16} span_id={'cd' * 8}"
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["env"]["TRACEPARENT"] == f"00-{'ab' * 16}-{'cd' * 8}-01"
    assert seen["env"]["SORTYARD_STATS_FILE"].endswith(worker.STATS_FILE)

    # Stopped short of a commit, the result fails, and still carries what the agent reported.
    status, text = run_worker(tmp_path / "job-2", brief('stats:{"turns": 2}|fail'), stats=True)
    result = json.loads(text)
    assert status == 1 and result["outcome"] == "failed" and result["stats"]["turns"] == 2
    assert "timeout" not in result  # it failed; it was not stopped

    # No writer, or a stats file that is no JSON object of numbers: the worker's own numbers,
    # and the limits the brief sets.
    limited = {**brief("stats:[1, 2]|commit:fix.txt"), "max_turns": 30, "max_tool_calls": 90}
    status, text = run_worker(tmp_path / "job-3", limited, stats=True)
    stats = json.loads(text)["stats"]
    assert status == 0 and set(stats) == {
        "duration_ms",
        "agent_seconds",
        "max_turns",
        "max_tool_calls",
    }
    assert (stats["max_turns"], stats["max_tool_calls"]) == (30, 90)

    # An agent the worker stops at its limit: the failed result says it timed out.
    stopped = {**brief("hang:late.txt"), "limit_seconds": 10, "agent_seconds": 1}
    status, text = run_worker(tmp_path / "job-4", stopped, block_sigterm=True, stats=True)
    result = json.loads(text)
    assert status == 1 and result["outcome"] == "failed" and result["timeout"] is True
    assert "stopped at its limit" in result["reason"] and result["stats"]["agent_seconds"] <= 1


def test_stats_fit_the_termination_message() -> None:
    """Stats are kept only when the result with them fits its budget; every field at its most
    fits beside a failed result's reason."""
    most = dict.fromkeys(telemetry.STATS, telemetry.STAT_MAX)
    failed = {"outcome": "failed", "reason": "x" * 500}
    assert worker._with_stats(failed, most)["stats"] == most
    assert len(worker._fit(worker._with_stats(failed, most))) <= worker.RESULT_BUDGET
    # Where the command-class numbers would not fit beside the others, they go first, and the
    # others are kept as they were before those were added.
    base = {k: v for k, v in most.items() if not k.startswith("cmd_")}
    finding = {"text": ""}
    tight: dict[str, Any] = {"outcome": "findings", "head": "a" * 40, "findings": [finding]}
    room = worker.RESULT_BUDGET - len(worker._fit(worker._with_stats(tight, base)))
    finding["text"] = "y" * room
    assert worker._with_stats(tight, base)["stats"] == base  # base stats alone just fit
    assert worker._with_stats(tight, most)["stats"] == base  # the cmd_* ones go first
    full = {"outcome": "findings", "head": "a" * 40, "findings": [{"text": "y" * 2700}]}
    assert "stats" not in worker._with_stats(full, most)
    assert telemetry.clean_stats({"turns": True, "tool_calls": 2.0, "compactions": 10**13}) == {}


def test_a_record_arriving_after_close_is_dropped_counted_and_said(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A trace pass under way in a thread when the process shut down may queue its spans and
    points after `close`: each is dropped at once, counted and logged, never left queued where
    nothing would send or count it."""
    now = datetime.now(UTC)
    with collecting() as otlp:
        otlp.refusing = True
        tracer = telemetry.Tracer("t", otlp.url + "/v1/traces", interval=3600)
        meter = telemetry.Meter("t", otlp.url + "/v1/metrics", interval=3600)
        tracer.close(timeout=0.1)
        meter.close(timeout=0.1)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            tracer.span(
                "late", trace="ab" * 16, span="0" * 15 + "1", start=now, end=now, attributes={}
            )
            meter.add("sortyard.items", 1, unit="1", attributes={})
        assert tracer.dropped == 1 and not tracer._outbox
        assert "1 spans arrived after it stopped, dropped" in caplog.text
        assert meter.dropped >= 1 and not meter._outbox
        assert tracer.close() == 0 and meter.close() == 0
