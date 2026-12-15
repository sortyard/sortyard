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
import traceback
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


def assert_windows_follow(points: list[Point]) -> None:
    """Each stream's (a name and its attributes) delta windows, in the order received, follow
    one another without overlap and are never empty: what a collector's delta-to-cumulative
    step takes whole."""
    last: dict[tuple[str, str], int] = {}
    for point in points:
        stream = (point.name, json.dumps(point.attributes, sort_keys=True))
        start, end = int(point.raw["startTimeUnixNano"]), int(point.raw["timeUnixNano"])
        assert start < end, point
        assert start >= last.get(stream, 0), point
        last[stream] = end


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
                assert_windows_follow(points)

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
def test_counting_a_part_does_not_mark_its_span_sent(tmp_path: pathlib.Path) -> None:
    """The meter's marks are its own: an item counted while it runs with only the metrics
    endpoint set still has every finished stay and its build Job sent as spans once a tracer
    is configured, and the meter counts none of them again."""

    async def scenario() -> None:
        with collecting() as otlp:
            async with world(tmp_path, adopted=None) as w:
                providers(w)
                w.env["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"] = otlp.url + "/v1/metrics"
                assert w.admit(ITEM).status == 201
                service = Service(w)
                try:
                    await drive(w, service, lambda: w.states()[ITEM] == "reviewing", "review")
                finally:
                    await service.kill()  # its last pass counts what has ended
                left = HAPPY[: HAPPY.index("reviewing")]
                counted = list(otlp.points)
                stays = named(counted, "sortyard.stay.duration")
                assert sorted(p.attributes["state"] for p in stays) == sorted(left)
                assert otlp.spans == []

                tracer = telemetry.Tracer("sortyard-kernel", otlp.url + "/v1/traces", interval=3600)
                meter = telemetry.Meter("sortyard-kernel", otlp.url + "/v1/metrics", interval=3600)
                traces.TraceExporter(tracer, w.connect, meter).run_pass()
                tracer.flush()
                meter.flush()
                assert otlp.violations == []
                assert {f"stay {state}" for state in left} | {"job build"} <= {
                    span.name for span in otlp.spans
                }
                assert len(otlp.points) == len(counted)  # nothing counted twice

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
    query = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/tenant/?access=example"}
    assert telemetry.metrics_endpoint_of(query) == (
        "http://collector:4318/tenant/v1/metrics?access=example"
    )
    assert telemetry.endpoint_of(query) == "http://collector:4318/tenant/v1/traces?access=example"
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
        meter.add("sortyard.job.count", 1, unit="{job}", attributes={})
        meter.add("sortyard.job.count", 1, unit="{job}", attributes={})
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


def test_a_base_endpoint_with_a_query_reaches_the_metrics_receiver() -> None:
    """A base endpoint's query stays a query: the request still goes to /v1/metrics."""
    with collecting() as otlp:
        env = {"OTEL_EXPORTER_OTLP_ENDPOINT": otlp.url + "?access=example"}
        meter = telemetry.Meter.from_env("sortyard-kernel", env)
        assert meter is not None
        record(meter)
        meter.flush()
        assert meter.exported == 1 and otlp.violations == []
        assert otlp.paths == ["/v1/metrics?access=example"]


def test_a_configured_content_type_does_not_relabel_the_json_body() -> None:
    """A header the environment names that describes the body (its type, length or encoding)
    is not sent: the body is JSON and labelled so, for metrics and spans alike; other headers
    go as configured."""
    env = {
        "OTEL_EXPORTER_OTLP_HEADERS": (
            "content-type=application/x-protobuf,Content-Encoding=gzip,"
            "Content-Length=1,x-tenant=acme"
        )
    }
    with collecting() as otlp:
        env["OTEL_EXPORTER_OTLP_ENDPOINT"] = otlp.url
        meter = telemetry.Meter.from_env("sortyard-kernel", env)
        tracer = telemetry.Tracer.from_env("sortyard-kernel", env)
        assert meter is not None and tracer is not None
        record(meter)
        request = meter.request([{"name": "n", "kind": "sum", "unit": "1", "point": {}}])
        headers = {k.lower(): v for k, v in request.header_items()}
        assert headers["content-type"] == "application/json"
        assert "content-encoding" not in headers and headers["x-tenant"] == "acme"
        meter.flush()
        tracer.span(
            "stay building",
            trace="0" * 32,
            span="1" * 16,
            start=NOW,
            end=NOW + timedelta(seconds=1),
            attributes={},
        )
        tracer.flush()
        assert otlp.violations == []
        assert (meter.exported, tracer.exported) == (1, 1)


def test_a_number_outside_its_wire_field_is_not_sent(caplog: pytest.LogCaptureFixture) -> None:
    """A sum's whole value is an int64 on the wire, and so is an attribute's: one past its range
    is not queued (the point) or left out (the attribute), so it cannot have a batch refused."""
    caplog.set_level(logging.WARNING, "sortyard.telemetry")
    with collecting() as otlp:
        meter = telemetry.Meter("sortyard-kernel", otlp.url + "/v1/metrics", interval=3600)
        meter.add("sortyard.agent.tokens", 2**63, unit="{token}", attributes={})
        meter.add("sortyard.agent.tokens", 2**63 - 1, unit="{token}", attributes={"big": 2**63})
        record(meter, low=-(2**63) - 1, least=-(2**63))
        meter.flush()
        assert otlp.violations == [] and meter.exported == 2
        tokens, stay = otlp.points
        assert tokens.raw["asInt"] == str(2**63 - 1) and tokens.attributes == {}
        assert stay.attributes == {"state": "building", "n": 0, "least": -(2**63)}
        assert "metric sortyard.agent.tokens not queued" in caplog.text
        assert telemetry.attribute("big", 2**63) is None


def test_concurrent_parts_counted_out_of_order_get_windows_that_follow() -> None:
    """A stream's delta windows are the meter's, not the times of what it counts: two Jobs
    that ran at the same time with the same attributes, counted in either order, give points
    whose windows follow one another; another stream keeps its own."""
    with collecting() as otlp:
        meter = telemetry.Meter("sortyard-kernel", otlp.url + "/v1/metrics", interval=3600)
        job = {"mode": "build", "outcome": "built", "provider": "claude", "model": "opus"}
        meter.add("sortyard.job.count", 1, unit="{job}", attributes=job)
        meter.add("sortyard.job.count", 1, unit="{job}", attributes={**job, "mode": "review"})
        meter.add("sortyard.job.count", 1, unit="{job}", attributes=job)
        record(meter)
        record(meter)
        meter.flush()
        assert otlp.violations == [] and meter.exported == 5
        assert_windows_follow(otlp.points)
        build = [p for p in named(otlp.points, "sortyard.job.count") if p.attributes == job]
        assert build[0].raw["timeUnixNano"] == build[1].raw["startTimeUnixNano"]


def test_reversed_attribute_order_is_one_stream_with_windows_that_follow() -> None:
    """The same attribute pairs in any order are one OTLP stream, so they share one run of
    windows: with an outbox of two, the two points kept still follow one another."""
    with collecting() as otlp:
        meter = telemetry.Meter(
            "sortyard-kernel", otlp.url + "/v1/metrics", interval=3600, outbox=2
        )
        job = {"mode": "build", "outcome": "built", "provider": "claude", "model": "opus"}
        backwards = dict(reversed(job.items()))
        assert list(backwards) != list(job)
        for attributes in (job, backwards, job):
            meter.add("sortyard.job.count", 1, unit="{job}", attributes=attributes)
        meter.flush()
        assert otlp.violations == [] and meter.exported == 2 and meter.dropped == 1
        assert_windows_follow(otlp.points)
        kept = [(int(p.raw["startTimeUnixNano"]), int(p.raw["timeUnixNano"])) for p in otlp.points]
        assert kept[0][1] == kept[1][0]


URL_PASSWORD = "s3cret-pw-4318"
URL_WITH_PASSWORD = f"http://otel-user:{URL_PASSWORD}@ho\uff0fst.example:4318"
# An unmatched bracket with a backslash before the user information separator: a parser that
# split the authority at the backslash would take the password for the host.
BRACKET_WITH_PASSWORD = f"http://[otel-user\\:{URL_PASSWORD}@collector.example:4318"
MALFORMED = [URL_WITH_PASSWORD, BRACKET_WITH_PASSWORD, f"http://otel-user:{URL_PASSWORD}\\x@[h"]


@pytest.mark.parametrize("url", MALFORMED)
@pytest.mark.parametrize(
    "variable",
    [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "SORTYARD_OTLP_PROXY",
    ],
)
def test_a_url_that_does_not_parse_never_shows_its_password(
    variable: str, url: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A URL setting urllib cannot parse (a fullwidth slash in the host) stops the kernel at
    start with an error naming only the setting and a fixed placeholder, never any piece of the
    URL: not in what it prints, not in a traceback of the error the settings raise."""
    from tests.test_kernel_service import environment

    env = {**environment(tmp_path), variable: url}
    assert kernel.main([], env) == 2
    printed = capsys.readouterr()
    assert f"{variable} is not a URL: <invalid endpoint>" in printed.err
    assert URL_PASSWORD not in printed.err + printed.out and "otel-user" not in printed.err
    with pytest.raises(kernel.SettingsError) as raised:
        kernel.Settings.from_env(env)
    shown = "".join(traceback.format_exception(raised.value))
    assert URL_PASSWORD not in shown and "otel-user" not in shown
    with pytest.raises(ValueError) as direct:
        telemetry.proxy_host(telemetry.proxy_of(env))
        telemetry.Tracer.from_env("sortyard-kernel", env)
        telemetry.Meter.from_env("sortyard-kernel", env)
    shown = "".join(traceback.format_exception(direct.value))
    assert URL_PASSWORD not in shown and direct.value.__suppress_context__


@pytest.mark.parametrize("url", [*MALFORMED, f"http://u:{URL_PASSWORD}/\uff0f@h"])
def test_an_endpoint_that_does_not_parse_is_labelled_by_a_fixed_placeholder(url: str) -> None:
    assert telemetry._shown(url) == "<invalid endpoint>"
    tracer = telemetry.Tracer("sortyard-kernel", url)
    assert tracer._shown == "<invalid endpoint>"


def test_a_valid_endpoint_is_labelled_by_its_parsed_scheme_host_and_port_only() -> None:
    assert telemetry._shown(f"http://u:{URL_PASSWORD}@c.example:4318/v1/m?k=v") == (
        "http://c.example:4318"
    )
    assert telemetry._shown("https://c.example/v1/metrics") == "https://c.example"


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
