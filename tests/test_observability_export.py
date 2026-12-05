"""The services export metrics and traces (SY-DEC-036 item 13; OBS-010, OBS-012).

A scripted item lifecycle through the real kernel service, engine and ledger (the world of
`tests/runtime_harness.py`) produces the transition counts and the time-in-state series with
the item's project and lane labels, and a worker Job that fails increments the Job-outcome
series with the reason the cluster gave, once. The API counts its requests by operation and
serves its metrics, behind the scrape token when one is set. The formats are the ones the
deployment's stack reads: Prometheus text and OTLP/HTTP JSON.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import pathlib
import re
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from sortyard.lane.jobs import BRIEF_KEY
from sortyard.services.kernel_telemetry import KernelTelemetry
from sortyard.telemetry import Registry, Tracer, serve_metrics
from tests.api_harness import running_api
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

HAPPY = ["admitted", "preflight", "building", "checking", "reviewing", "merging", "merged"]
WHERE = {"project": "proj-a", "lane": "walwarden"}


def jobs_of(w: World, item: str) -> list[str]:
    names = []
    for name in w.cluster.names("job"):
        brief = json.loads(w.cluster.get("configmap", name)["data"][BRIEF_KEY])
        if brief["item"] == item:
            names.append(name)
    return names


def transitions(w: World, item: str) -> list[tuple[str | None, str]]:
    return [
        (event["transition"]["from"], event["transition"]["to"])
        for event in w.timeline(item)
        if event["transition"]["name"] != "escalation"
    ]


@requires_postgres
def test_item_lifecycle_and_a_failed_job_are_exported(tmp_path: pathlib.Path) -> None:
    telemetry = KernelTelemetry()

    async def scenario() -> None:
        async with world(tmp_path) as w:
            w.held.add("ITEM-2")  # its build Job never reports: the cluster fails it
            assert w.admit("ITEM-1").status == 201
            assert w.admit("ITEM-2").status == 201
            service = Service(w, telemetry)
            try:
                await drive(
                    w,
                    service,
                    lambda: w.states().get("ITEM-1") == "merged" and bool(jobs_of(w, "ITEM-2")),
                    "ITEM-1 merged and ITEM-2 dispatched",
                )
                (failed,) = jobs_of(w, "ITEM-2")
                w.cluster.fail(failed, reason="BackoffLimitExceeded")
                await drive(
                    w,
                    service,
                    lambda: telemetry.job_outcomes.value(outcome="failed") > 0,
                    "the failed Job seen",
                )
                for _ in range(3):  # looked at again: still counted once
                    await service.run_pass()
            finally:
                await service.kill()
            assert w.path("ITEM-1") == HAPPY
            one, two = transitions(w, "ITEM-1"), transitions(w, "ITEM-2")

        # Every recorded transition is counted once, with the item's project and lane.
        counted = telemetry.transitions
        assert counted.value(**WHERE) == len(one) + len(two)
        assert counted.value() == len(one) + len(two)
        for left, entered in itertools.pairwise(HAPPY):
            expected = sum(1 for move in one + two if move == (left, entered))
            assert counted.value(**WHERE, from_state=left, state=entered) == expected
        assert counted.value(**WHERE, from_state="merging", state="merged") == 1

        # Time in state: one observation per state left, labelled by the state left.
        stays = telemetry.time_in_state
        for state in HAPPY[:-1]:
            times = sum(1 for move in one + two if move[0] == state)
            assert stays.count(**WHERE, state=state) == times, state
        assert stays.count(**WHERE, state="building") == 1  # ITEM-2 is in it still
        assert stays.sum(**WHERE) >= 0

        # The failed Job: once, with the cluster's reason, in the stage it was dispatched in.
        outcomes = telemetry.job_outcomes
        assert outcomes.value(outcome="failed") == 1
        assert (
            outcomes.value(
                **WHERE, stage="building", outcome="failed", reason="BackoffLimitExceeded"
            )
            == 1
        )
        assert outcomes.value(**WHERE, outcome="succeeded") == 2  # ITEM-1's build and review
        assert telemetry.dispatches.value(**WHERE, stage="building") == 2
        assert telemetry.dispatches.value(**WHERE, stage="reviewing") == 1
        assert telemetry.owner_calls.value(**WHERE, result="answered") > 0

        # As the deployment's scraper reads it.
        text = telemetry.registry.render()
        labels = 'project="proj-a",lane="walwarden"'
        assert (
            "sortyard_item_transitions_total{" + labels + ',from_state="merging",state="merged",'
        ) in text
        assert (
            f'sortyard_item_state_seconds_bucket{{{labels},state="reviewing",le="+Inf"}} 1' in text
        )
        assert (
            f'sortyard_job_outcomes_total{{{labels},stage="building",outcome="failed",'
            'reason="BackoffLimitExceeded"} 1'
        ) in text
        assert re.search(r"^# TYPE sortyard_item_state_seconds histogram$", text, re.M)

        # One span per stay left, all of an item's in one trace.
        spans = telemetry.tracer.spans()
        mine = [
            s
            for s in spans
            if {"key": "sortyard.item", "value": {"stringValue": "ITEM-1"}} in s["attributes"]
        ]
        assert [s["name"] for s in mine] == [f"stay {state}" for state in HAPPY[:-1]]
        assert len({s["traceId"] for s in mine}) == 1

    asyncio.run(scenario())


def test_metrics_endpoint_and_scrape_token() -> None:
    registry = Registry()
    registry.counter("sortyard_x_total", "x", ("project",)).inc(project='a"b')
    server = serve_metrics(registry, "127.0.0.1", 0, token="s3cret")
    url = f"http://127.0.0.1:{server.server_address[1]}/metrics"
    try:
        try:
            urllib.request.urlopen(url, timeout=5)
            raise AssertionError("a scrape without the token was answered")
        except urllib.error.HTTPError as refused:
            assert refused.code == 401
        request = urllib.request.Request(url, headers={"Authorization": "Bearer s3cret"})
        with urllib.request.urlopen(request, timeout=5) as reply:
            assert reply.headers["Content-Type"].startswith("text/plain; version=0.0.4")
            assert 'sortyard_x_total{project="a\\"b"} 1' in reply.read().decode()
    finally:
        server.shutdown()
        server.server_close()


def test_spans_go_to_the_collector_and_a_refusal_is_counted() -> None:
    received: list[dict[str, Any]] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path != "/v1/traces":
                self.send_error(503)
                return
            received.append(json.loads(body))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{collector.server_address[1]}"
    try:
        registry = Registry()
        env = {"OTEL_EXPORTER_OTLP_ENDPOINT": base}
        tracer = Tracer.from_env("sortyard-kernel", registry, env)
        start = datetime(2026, 12, 5, tzinfo=UTC)
        tracer.span(
            "stay building",
            trace="a" * 32,
            span="b" * 16,
            start=start,
            end=start + timedelta(seconds=3),
            attributes={"sortyard.project": "proj-a"},
        )
        tracer.flush()
        (sent,) = received
        resource = sent["resourceSpans"][0]
        assert resource["resource"]["attributes"][0]["value"]["stringValue"] == "sortyard-kernel"
        (span,) = resource["scopeSpans"][0]["spans"]
        assert span["traceId"] == "a" * 32 and span["name"] == "stay building"
        assert int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"]) == 3 * 10**9
        assert tracer.exported.value() == 1

        refused = Tracer("sortyard-kernel", registry, base + "/elsewhere")
        refused.span("x", trace="c" * 32, span="d" * 16, start=start, end=start, attributes={})
        refused.flush()  # answered 503: dropped, counted, nothing raised
        assert tracer.dropped.value(why="export_failed") == 1
    finally:
        collector.shutdown()
        collector.server_close()


@requires_postgres
def test_the_api_counts_requests_by_operation_and_project_and_serves_them() -> None:
    for api in running_api():
        assert api.ws("GET", "/projects/proj-a/queue", "viewer").status == 200
        assert api.ws("GET", "/projects/proj-a/queue").status == 401
        with urllib.request.urlopen(api.base + "/metrics", timeout=5) as reply:
            assert reply.headers["Content-Type"].startswith("text/plain; version=0.0.4")
            text = reply.read().decode()
        series = 'operation="getProjectQueue",project="proj-a"'
        assert f'sortyard_api_requests_total{{{series},status="200"}} 1' in text
        assert f'sortyard_api_requests_total{{{series},status="401"}} 1' in text
        assert f"sortyard_api_request_duration_seconds_count{{{series}}} 2" in text
