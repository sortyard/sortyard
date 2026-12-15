"""Acceptance (SY-DEC-036 item 13, the metrics half of components/04): the kernel exports metrics
beside its traces.

The user flow runs in the runtime harness (tests/runtime_harness.py): the API service, the kernel
service as its console script runs it, the engine, a fresh Postgres and the real
`sortyard-worker` entry point, against the strict GitHub and Kubernetes fakes. The collector is
the strict fake OTLP/HTTP collector (tests/fake_otlp.py), which now serves the metrics service
too, held to the opentelemetry-proto v1.5.0 metrics definitions vendored in
tests/contracts/otlp/.

Each point is recorded where the trace export already counts each part once
(`sortyard.lane.traces`), so a stay, a Job attempt and an item are each counted once:
`sortyard.stay.duration`, `sortyard.job.count`, `sortyard.agent.tokens`, `sortyard.item.ended`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from sortyard import telemetry
from sortyard.lane import traces
from sortyard.services import kernel
from tests.fake_otlp import (
    METRICS_REQUEST,
    PROTO_ROOT,
    PROTOS,
    Point,
    collecting,
)
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world
from tests.test_traces import BUILD_STATS, HAPPY, ITEM, SECRET, providers

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def named(points: list[Point], name: str) -> list[Point]:
    return [point for point in points if point.name == name]


def seconds(raw: dict[str, Any]) -> float:
    return (int(raw["endTimeUnixNano"]) - int(raw["startTimeUnixNano"])) / 1e9


async def merged_item(w: World) -> None:
    """Admit ITEM and drive it to merged through the kernel service, which then stops (its
    last export pass and flush run as it does)."""
    assert w.admit(ITEM).status == 201
    service = Service(w)
    try:
        await drive(w, service, lambda: w.states()[ITEM] == "merged", "merged")
    finally:
        await service.kill()


async def withdrawn_item(w: World) -> None:
    """Admit ITEM, hold its build Job's pod, and withdraw it mid-build."""
    w.held.add(ITEM)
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


@requires_postgres
def test_an_item_through_the_kernel_is_counted_once_on_the_collector(
    tmp_path: pathlib.Path,
) -> None:
    """CASE 1-3: an item admitted to merged with the endpoint set (traces and metrics both)
    gives one `sortyard.stay.duration` point per stay it left, whose sum is the stay's seconds
    (its span's) and whose attributes are its state, outcome, cause, lane and risk tier; one
    `sortyard.job.count` per Job attempt; the build's stats' tokens by kind and none for the
    review, which wrote no stats; and one `sortyard.item.ended`, merged. A second export pass
    sends no second point."""

    async def scenario() -> None:
        with collecting() as otlp:
            async with world(tmp_path, adopted=None) as w:
                providers(w)
                w.env["OTEL_EXPORTER_OTLP_ENDPOINT"] = otlp.url + "/"
                await merged_item(w)
                assert w.path(ITEM) == HAPPY
                assert otlp.violations == []
                points = list(otlp.points)
                assert {p.resource["service.name"] for p in points} == {"sortyard-kernel"}

                # CASE 1: each stay left, once, its seconds those of its span.
                stays = named(points, "sortyard.stay.duration")
                assert all(p.kind == "histogram" for p in stays)
                assert sorted(p.attributes["state"] for p in stays) == sorted(HAPPY[:-1])
                spans = {
                    s.attributes["sortyard.stay.state"]: s
                    for s in otlp.spans
                    if "sortyard.stay.state" in s.attributes
                }
                root = next(s for s in otlp.spans if s.parent is None)
                for point in stays:
                    span = spans[point.attributes["state"]]
                    assert point.raw["count"] in ("1", 1)
                    assert point.value == pytest.approx(seconds(span.raw), abs=1e-5)
                    assert point.attributes["cause"] == span.attributes["sortyard.stay.cause"]
                    assert point.attributes.get("outcome") == span.attributes.get(
                        "sortyard.stay.outcome"
                    )
                    assert point.attributes["lane"] == root.attributes["sortyard.lane"]
                    assert point.attributes["risk_tier"] == "medium"
                    assert set(point.attributes) <= {
                        "state",
                        "outcome",
                        "cause",
                        "lane",
                        "risk_tier",
                    }
                outcomes = {p.attributes["state"]: p.attributes.get("outcome") for p in stays}
                assert outcomes["checking"] == "green"

                # CASE 2: one count per Job attempt; the build's tokens, none for the review.
                jobs = named(points, "sortyard.job.count")
                assert sorted(p.attributes["mode"] for p in jobs) == ["build", "review"]
                job_spans = {s.name: s for s in otlp.spans if s.name.startswith("job ")}
                for point in jobs:
                    assert point.kind == "sum" and point.value == 1
                    assert point.data["isMonotonic"] is True
                    span = job_spans[f"job {point.attributes['mode']}"]
                    assert point.attributes["outcome"] == span.attributes["sortyard.job.outcome"]
                    for key in ("provider", "model"):
                        assert point.attributes[key] == span.attributes[f"sortyard.harness.{key}"]
                tokens = named(points, "sortyard.agent.tokens")
                assert {p.attributes["mode"] for p in tokens} == {"build"}
                by_kind = {p.attributes["kind"]: p.value for p in tokens}
                assert by_kind == {
                    "input": BUILD_STATS["input_tokens"],
                    "output": BUILD_STATS["output_tokens"],
                    "cache_read": BUILD_STATS["cache_read_tokens"],
                }  # cache_write was -1 in the stats file: not a count, not sent
                build = job_spans["job build"]
                assert {p.attributes["provider"] for p in tokens} == {
                    build.attributes["sortyard.harness.provider"]
                }

                # CASE 3: the item ended, merged.
                (ended,) = named(points, "sortyard.item.ended")
                assert ended.value == 1
                assert ended.attributes == {
                    "merged": True,
                    "lane": root.attributes["sortyard.lane"],
                }

                # A second export pass sends no second point.
                meter = telemetry.Meter("sortyard-kernel", otlp.url + "/v1/metrics", interval=3600)
                again = traces.TraceExporter(None, w.connect, meter)
                again.run_pass()
                meter.flush()
                assert len(otlp.points) == len(points)
                assert meter.exported == 0 and otlp.violations == []
                assert SECRET not in otlp.sent()

    asyncio.run(scenario())


@requires_postgres
def test_only_the_traces_endpoint_sends_no_metric(tmp_path: pathlib.Path) -> None:
    """CASE 7: with only the traces endpoint set, the spans go and no metric is sent."""

    async def scenario() -> None:
        with collecting() as otlp:
            async with world(tmp_path, adopted=None) as w:
                w.env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = otlp.url + "/v1/traces"
                await withdrawn_item(w)
                assert otlp.violations == []
                assert otlp.spans and otlp.points == []
                assert set(otlp.paths) == {"/v1/traces"}

    asyncio.run(scenario())


@requires_postgres
def test_only_the_metrics_endpoint_sends_points_and_no_span(tmp_path: pathlib.Path) -> None:
    """CASE 7 (and CASE 3, not merged): with only the metrics endpoint set, an item withdrawn
    mid-build sends its points and no span: the stays it left, its build Job (withdrawn) and
    the item ended with merged false."""

    async def scenario() -> None:
        with collecting() as otlp:
            async with world(tmp_path, adopted=None) as w:
                w.env["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"] = otlp.url + "/v1/metrics"
                await withdrawn_item(w)
                assert otlp.violations == []
                assert otlp.spans == [] and otlp.points
                assert set(otlp.paths) == {"/v1/metrics"}
                (ended,) = named(otlp.points, "sortyard.item.ended")
                assert ended.attributes["merged"] is False
                (job,) = named(otlp.points, "sortyard.job.count")
                assert job.attributes["mode"] == "build"
                assert job.attributes["outcome"] == "withdrawn"
                states = [
                    p.attributes["state"] for p in named(otlp.points, "sortyard.stay.duration")
                ]
                assert "building" in states and len(states) == len(set(states))
                assert named(otlp.points, "sortyard.agent.tokens") == []  # no stats

    asyncio.run(scenario())


@requires_postgres
def test_with_neither_endpoint_nothing_is_built(tmp_path: pathlib.Path) -> None:
    """CASE 7: with neither endpoint set, no tracer, no meter and no export loop is built."""

    async def scenario() -> None:
        async with world(tmp_path, adopted=None) as w:
            for key in [k for k in w.env if k.startswith("OTEL_")]:
                del w.env[key]
            settings = w.settings()
            assert settings.otlp_endpoint is None and settings.otlp_metrics_endpoint is None
            assert kernel.assemble(settings).exporter is None
            assert telemetry.Meter.from_env("s", w.env) is None
            assert telemetry.Tracer.from_env("s", w.env) is None

    asyncio.run(scenario())


def test_the_endpoints_the_environment_names() -> None:
    """CASE 7 at the settings: the metrics URL is its own variable, or the base + /v1/metrics;
    the traces-only variable names no metrics endpoint."""
    base = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/"}
    assert telemetry.metrics_endpoint_of(base) == "http://collector:4318/v1/metrics"
    assert telemetry.endpoint_of(base) == "http://collector:4318/v1/traces"
    full = {"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "https://c/m", **base}
    assert telemetry.metrics_endpoint_of(full) == "https://c/m"
    only_traces = {"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://c/v1/traces"}
    assert telemetry.metrics_endpoint_of(only_traces) is None
    assert telemetry.Meter.from_env("s", only_traces) is None
    only_metrics = {"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://c/v1/metrics"}
    assert telemetry.endpoint_of(only_metrics) is None


def record(meter: telemetry.Meter, n: int = 0, **attributes: Any) -> None:
    meter.histogram(
        "sortyard.stay.duration",
        1.5 + n,
        unit="s",
        start=NOW,
        end=NOW + timedelta(seconds=1.5 + n),
        attributes={"state": "building", "n": n, **attributes},
    )


def test_a_request_is_a_valid_export_metrics_service_request() -> None:
    """CASE 4: the body is an ExportMetricsServiceRequest by the vendored protos, POSTed to
    /v1/metrics as application/json, in delta temporality, its resource sortyard-kernel; the
    fake takes the official example and refuses what the encoding does not allow."""
    example = json.loads((PROTO_ROOT / "examples" / "metrics.json").read_text())
    assert PROTOS.check(example, METRICS_REQUEST) == []
    broken = json.loads(json.dumps(example))
    broken["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["sum"][
        "aggregationTemporality"
    ] = "AGGREGATION_TEMPORALITY_DELTA"  # an enum by name
    assert PROTOS.check(broken, METRICS_REQUEST)
    assert PROTOS.check({"resourceSpans": []}, METRICS_REQUEST)  # a trace body is not one

    with collecting() as otlp:
        meter = telemetry.Meter("sortyard-kernel", otlp.url + "/v1/metrics", interval=3600)
        record(meter)
        meter.add("sortyard.job.count", 1, unit="{job}", start=NOW, end=NOW, attributes={})
        meter.add("sortyard.job.count", 1, unit="{job}", start=NOW, end=NOW, attributes={})
        meter.flush()
        assert otlp.violations == [] and otlp.paths == ["/v1/metrics"]
        assert meter.exported == 3
        body = json.loads(otlp.bodies[0])
        assert PROTOS.check(body, METRICS_REQUEST) == []
        (resource,) = body["resourceMetrics"]
        assert resource["resource"]["attributes"] == [
            {"key": "service.name", "value": {"stringValue": "sortyard-kernel"}}
        ]
        (scope,) = resource["scopeMetrics"]
        by_name = {m["name"]: m for m in scope["metrics"]}
        assert set(by_name) == {"sortyard.stay.duration", "sortyard.job.count"}
        delta = 1  # AGGREGATION_TEMPORALITY_DELTA in metrics.proto
        assert by_name["sortyard.stay.duration"]["histogram"]["aggregationTemporality"] == delta
        assert by_name["sortyard.job.count"]["sum"]["aggregationTemporality"] == delta
        assert len(by_name["sortyard.job.count"]["sum"]["dataPoints"]) == 2
        (histogram,) = named(otlp.points, "sortyard.stay.duration")
        assert histogram.value == 1.5 and histogram.raw["bucketCounts"] == ["1"]


class Redirecting:
    """A server that answers every request with a redirect to `to`."""

    def __init__(self, to: str) -> None:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(307)
                self.send_header("Location", to)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_refused_requeued_full_dropped_no_redirect_endpoint_logged_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CASE 5: a refused batch goes again on the next flush; a full outbox drops the oldest and
    counts it; a redirect is not followed; a failed export logs the endpoint's scheme, host and
    port only."""
    caplog.set_level(logging.WARNING, "sortyard.telemetry")
    with collecting() as otlp:
        otlp.refusing = True
        url = otlp.url + "/v1/metrics?key=hidden"
        meter = telemetry.Meter("sortyard-kernel", url, interval=3600, outbox=3)
        for n in range(5):
            record(meter, n)
        assert meter.dropped == 2  # the oldest two
        meter.flush()
        meter.flush()
        assert (meter.exported, meter.failed, meter.dropped) == (0, 2, 2)
        otlp.refusing = False
        meter.flush()
        assert meter.exported == 3
        assert [p.attributes["n"] for p in otlp.points] == [2, 3, 4]
        assert otlp.violations == []
        port = otlp.url.rsplit(":", 1)[1]
        assert f"http://127.0.0.1:{port}" in caplog.text
        assert "hidden" not in caplog.text and "/v1/metrics" not in caplog.text

        away = Redirecting(otlp.url + "/v1/metrics")
        try:
            moved = telemetry.Meter("sortyard-kernel", away.url + "/v1/metrics", interval=3600)
            record(moved)
            moved.flush()
            assert (moved.exported, moved.failed) == (0, 1)
            assert len(otlp.points) == 3  # nothing reached the redirect's target
        finally:
            away.close()


def test_an_attribute_not_a_short_name_is_left_out() -> None:
    """CASE 6: a string attribute that is not a short name, or that the one redaction would
    mask, is left out of the point; names, numbers and flags stay."""
    with collecting() as otlp:
        meter = telemetry.Meter("sortyard-kernel", otlp.url + "/v1/metrics", interval=3600)
        record(
            meter,
            secret=SECRET,
            prose="the widget counts to ten",
            long="x" * 129,
            empty="",
            missing=None,
            merged=True,
            model="gpt-6.2-sol",
        )
        meter.flush()
        (point,) = otlp.points
        assert point.attributes == {
            "state": "building",
            "n": 0,
            "merged": True,
            "model": "gpt-6.2-sol",
        }
        assert SECRET not in otlp.sent() and "widget" not in otlp.sent()
        assert otlp.violations == []


def test_the_exporter_counts_each_part_once_on_its_meter() -> None:
    """The points are recorded where each part of a trace is sent: a stay left, a Job attempt
    seen to end (no token point without stats), the item when its root goes; with no tracer
    the meter is counted all the same."""

    class Kept:
        def __init__(self) -> None:
            self.points: list[tuple[str, float, dict[str, Any]]] = []

        def histogram(self, name: str, value: float, **more: Any) -> None:
            self.points.append((name, value, dict(more["attributes"])))

        def add(self, name: str, value: int, **more: Any) -> None:
            self.points.append((name, value, dict(more["attributes"])))

    t0 = NOW
    runs = [
        (1, "planning", "active", "planner", None, t0, None, None, None),
        (2, "building", "active", "lane", 2, t0 + timedelta(minutes=1), "outcome", None, None),
        (3, "checking", "active", "ci", None, t0 + timedelta(minutes=4), "outcome", "built", None),
    ]
    jobs: list[Any] = [
        (2, 0, t0, {"mode": "build", "provider": "claude", "model": "opus"}, t0, "built", {}),
    ]
    kept = Kept()
    exporter = traces.TraceExporter(None, None, kept)  # type: ignore[arg-type]
    facts = ("medium", "walwarden", False, None, None)
    parts = exporter._parts(runs, jobs, ended=False)
    exporter._spans("ws", ITEM, facts, runs, jobs, False, parts)
    names = [name for name, *_ in kept.points]
    assert sorted(names) == [
        "sortyard.job.count",
        "sortyard.stay.duration",
        "sortyard.stay.duration",
    ]
    building = next(p for p in kept.points if p[2].get("state") == "building")
    assert building[1] == 180.0
    assert building[2] == {
        "state": "building",
        "outcome": "built",
        "cause": "outcome",
        "lane": "walwarden",
        "risk_tier": "medium",
    }
