"""Acceptance (owner intent I123, the traces addendum): one trace per item, sent to SigNoz.

The user flow runs in the runtime harness (tests/runtime_harness.py) with tracing on: the API
service, the kernel service as its console script runs it, the engine, a fresh Postgres and the
real `sortyard-worker` entry point running each Job's three containers, against the strict
GitHub and Kubernetes fakes. The collector is the strict fake OTLP/HTTP collector
(tests/fake_otlp.py), held to the opentelemetry-proto definitions vendored in
tests/contracts/otlp/.

One item goes admitted to merged; its scripted agents report their stats where the worker says
(and junk beside them, a credential included). The collector then holds one trace for the item:
its root span is the workflow; each stay is a span under it (preflight, the build, CI, the
review, the merge); each Job dispatch is a span under its stay, with its class, its harness, the
agent's stats and its outcome. getItem shows the same trace id, and each Job's log carries it.
No attribute, and nothing else sent, holds a credential or any of the text the item carries.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sortyard import telemetry
from sortyard.services import worker
from tests.api_harness import WS
from tests.fake_otlp import PROTO_ROOT, PROTOS, FakeCollector, Span, collecting
from tests.pg import requires_postgres
from tests.runtime_harness import DEADLINE, Service, World, spec, world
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
    "duration_ms": 61000,
    "max_turns": 40,
    "max_tool_calls": 200,
}
REVIEW_STATS = {"turns": 3, "tool_calls": 5, "input_tokens": 30000, "output_tokens": 900}
# What a stats file may hold beside its numbers, none of which may leave the Job.
JUNK = {"note": SECRET, "cost_usd": 1.5, "cache_write_tokens": -1, "turns_left": 4}
STAYS = ["preflight", "building", "checking", "reviewing", "merging"]  # admitted is a queue
HAPPY = ["admitted", *STAYS, "merged"]


def providers(w: World) -> None:
    """The deployment runs each stage on a provider template (its defaults: build on claude
    opus, review on codex gpt-6.2-sol at high effort), each the scripted agent: the build
    reports its stats beside junk, the review its own."""
    build = agent_command(w.root, f"stats:{json.dumps({**BUILD_STATS, **JUNK})}|commit:fix.txt")
    review = agent_command(w.root, f"stats:{json.dumps(REVIEW_STATS)}|review", "review")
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

    # Each stay is a span under it, in the order the item went: preflight, the build, CI, the
    # review, the merge; each starts where the one before ended, inside the workflow.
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
    assert named["merging"].attributes["sortyard.item.merged"] is True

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
    # What happened, as each agent reported it; what it did not report is left out.
    assert {k: v for k, v in build.items() if k.startswith("sortyard.agent.")} == {
        f"sortyard.agent.{k}": v for k, v in BUILD_STATS.items() if not k.startswith("max_")
    }
    assert (build["sortyard.harness.max_turns"], build["sortyard.harness.max_tool_calls"]) == (
        40,
        200,
    )
    assert {k: v for k, v in review.items() if k.startswith("sortyard.agent.")} == {
        f"sortyard.agent.{k}": v for k, v in REVIEW_STATS.items()
    }
    assert "sortyard.harness.max_turns" not in review
    # How each ended.
    assert build["sortyard.job.outcome"] == "built" and review["sortyard.job.outcome"] == "approved"
    assert "sortyard.job.findings_raised" not in review  # an approval raises none

    # getItem shows the trace; each Job's log carries it.
    item = w.api.ws("GET", f"/items/{ITEM}", "viewer")
    assert item.status == 200 and item.body["trace_id"] == trace
    for span in jobs:
        dispatch = span.attributes["sortyard.job.dispatch"]
        read = w.api.ws("GET", f"/items/{ITEM}/log?dispatch={dispatch}", "viewer")
        assert read.status == 200, read.body
        said = [line["text"] for line in read.body["lines"] if line["container"] == "clone"]
        assert f"sortyard-worker: trace_id={trace} span_id={span.id}" in said

    # Names, numbers and flags only: no credential, and none of the item's text, was sent.
    sent = otlp.sent()
    for hidden in (SECRET, "the-lane-secret-value", TOKEN, *w.fake.minted()):
        assert hidden not in sent
    assert "Count to ten" not in sent and "widget" not in sent
    for span in ours:
        for value in span.attributes.values():
            assert not isinstance(value, str) or telemetry.is_name(value), value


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


def test_an_export_that_fails_never_reaches_the_kernel(caplog: pytest.LogCaptureFixture) -> None:
    """A collector that is down, or no collector at all: queueing a span returns at once, a send
    raises nothing, the spans are counted dropped, and the log names the host only."""
    now = datetime.now(UTC)

    def queue(tracer: telemetry.Tracer, count: int) -> None:
        for n in range(count):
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
        assert (down.dropped, down.exported) == (5, 0)
        otlp.refusing = False
        queue(down, 1)
        down.flush()
        assert (down.exported, len(otlp.spans)) == (1, 1) and otlp.violations == []
    gone = telemetry.Tracer("t", "http://127.0.0.1:9/v1/traces", interval=3600)
    queue(gone, 1)
    finished = threading.Event()

    def send() -> None:
        gone.flush()
        finished.set()

    threading.Thread(target=send, daemon=True).start()
    assert finished.wait(30) and gone.dropped == 1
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
    )
    result = json.loads(text)
    assert status == 0 and result["outcome"] == "built"
    assert result["stats"] == BUILD_STATS  # the junk is gone
    first = next(line for step, line in printed if step == "clone")
    assert first.strip() == f"sortyard-worker: trace_id={'ab' * 16} span_id={'cd' * 8}"
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["env"]["TRACEPARENT"] == f"00-{'ab' * 16}-{'cd' * 8}-01"
    assert seen["env"]["SORTYARD_STATS_FILE"].endswith(worker.STATS_FILE)

    # Stopped short of a commit, the result fails, and still carries what the agent reported.
    status, text = run_worker(tmp_path / "job-2", brief('stats:{"turns": 2}|fail'))
    result = json.loads(text)
    assert status == 1 and result["outcome"] == "failed" and result["stats"] == {"turns": 2}

    # A stats file that is no JSON object of numbers gives no stats; the result stands.
    status, text = run_worker(tmp_path / "job-3", brief("stats:[1, 2]|commit:fix.txt"))
    assert status == 0 and "stats" not in json.loads(text)


def test_stats_fit_the_termination_message() -> None:
    """Stats are kept only when the result with them fits its budget; every field at its most
    fits beside a failed result's reason."""
    most = dict.fromkeys(telemetry.STATS, telemetry.STAT_MAX)
    failed = {"outcome": "failed", "reason": "x" * 500}
    assert worker._with_stats(failed, most)["stats"] == most
    assert len(worker._fit(worker._with_stats(failed, most))) <= worker.RESULT_BUDGET
    full = {"outcome": "findings", "head": "a" * 40, "findings": [{"text": "y" * 2700}]}
    assert "stats" not in worker._with_stats(full, most)
    assert telemetry.clean_stats({"turns": True, "tool_calls": 2.0, "compactions": 10**13}) == {}
