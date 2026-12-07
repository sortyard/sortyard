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
import http.client
import itertools
import json
import logging
import pathlib
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from sortyard import telemetry
from sortyard.api import auth
from sortyard.lane.jobs import BRIEF_KEY, FAILED, RUNNING, SUCCEEDED, JobsError, JobStatus
from sortyard.lane.worker import item_label
from sortyard.services.kernel_telemetry import _OWE_WRITERS, KernelTelemetry
from sortyard.telemetry import Registry, Tracer, serve_metrics
from tests.api_harness import ITEM, OTHER_WS, WS, role_binding, running_api
from tests.pg import requires_postgres
from tests.runtime_harness import Service, World, drive, world

SCRAPE = "scrape-token"


def scrape(base: str) -> Any:
    """The API's /metrics, read with the scrape token (the API serves none without one)."""
    request = urllib.request.Request(
        base + "/metrics", headers={"Authorization": f"Bearer {SCRAPE}"}
    )
    return urllib.request.urlopen(request, timeout=5)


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
def test_item_lifecycle_and_a_failed_job_are_exported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SORTYARD_METRICS_TOKEN", SCRAPE)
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
            assert telemetry.settled(5)
            assert w.path("ITEM-1") == HAPPY
            # The admissions, by the project their body names (no path parameter has it).
            with scrape(w.api.base) as reply:
                api_text = reply.read().decode()
            assert 'operation="admitItem",project="proj-a",status="201"} 2' in api_text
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


def test_a_collector_redirect_carries_no_otlp_header_elsewhere() -> None:
    seen: list[tuple[str, str | None]] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path == "/v1/traces":
                self.send_response(307)
                self.send_header("Location", "/stolen")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{collector.server_address[1]}"
    try:
        registry = Registry()
        env = {"OTEL_EXPORTER_OTLP_ENDPOINT": base, "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=k"}
        tracer = Tracer.from_env("sortyard-kernel", registry, env)
        start = datetime(2026, 12, 5, tzinfo=UTC)
        tracer.span("x", trace="a" * 32, span="b" * 16, start=start, end=start, attributes={})
        tracer.flush()  # redirected: not followed, dropped and counted
        assert seen == [("/v1/traces", "k")]
        assert tracer.dropped.value(why="export_failed") == 1
        assert tracer.exported.value() == 0
    finally:
        collector.shutdown()
        collector.server_close()


def test_an_oversized_collector_reply_is_read_no_further_than_its_cap() -> None:
    """A collector answering with an endless body has at most REPLY_BYTES of it read (and one
    byte past, to see it goes on): the process's memory holds no more of the reply than that,
    and the batch, its reply unread whole (a rejection could be past the cap), is counted
    unconfirmed, never exported."""
    from sortyard import telemetry as module

    sent: list[int] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", str(1 << 40))  # a terabyte, it says
            self.end_headers()
            chunk = b"x" * 65536
            try:
                for _ in range(64):  # 4 MiB offered; far more than the cap
                    self.wfile.write(chunk)
                    sent.append(len(chunk))
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{collector.server_address[1]}"
    read: list[int] = []
    real = http.client.HTTPResponse.read

    def counting(self: http.client.HTTPResponse, amt: int | None = None) -> bytes:
        assert amt is not None and amt <= module.REPLY_BYTES  # never the whole reply
        got = real(self, amt)
        read.append(len(got))
        return got

    try:
        tracer = Tracer.from_env("sortyard-api", Registry(), {"OTEL_EXPORTER_OTLP_ENDPOINT": base})
        start = datetime(2026, 12, 5, tzinfo=UTC)
        tracer.span("x", trace="a" * 32, span="b" * 16, start=start, end=start, attributes={})
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(http.client.HTTPResponse, "read", counting)
            tracer.flush()
        assert tracer.exported.value() == 0
        assert tracer.dropped.value(why="unconfirmed") == 1
        assert sum(read) <= module.REPLY_BYTES + 1
    finally:
        collector.shutdown()
        collector.server_close()


@requires_postgres
def test_the_api_counts_requests_by_operation_and_project_and_serves_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[Tracer] = []
    from_env = Tracer.from_env

    def keep(service: str, registry: Registry, env: Any) -> Tracer:
        made.append(tracer := from_env(service, registry, env))
        return tracer

    monkeypatch.setattr(Tracer, "from_env", keep)
    monkeypatch.setenv("SORTYARD_METRICS_TOKEN", SCRAPE)
    caller = "00-" + "1" * 32 + "-" + "2" * 16 + "-01"
    for api in running_api():
        assert api.ws("GET", "/projects/proj-a/queue", "viewer").status == 200
        assert api.ws("GET", "/projects/proj-a/queue").status == 401
        # Names no one has, refused at the door or answered: no series of their own.
        for n in range(3):
            assert api.ws("GET", f"/projects/made-up-{n}/queue").status == 401
            api.ws("GET", f"/projects/invented-{n}/queue", "viewer")
        # The stored item's project, and the admission body's.
        assert api.ws("GET", f"/items/{ITEM}", "viewer").status == 200
        refused = api.ws("POST", "/items", "operator", {"id": "X-1", "project_id": "proj-a"})
        assert 400 <= refused.status < 500 and refused.status != 401
        # A request about an item is labelled with the stored item's project, never with
        # another project its body names.
        swapped = api.ws("GET", f"/items/{ITEM}", "viewer", {"project_id": "proj-b"})
        assert swapped.status == 200
        # A project an item merely stores, with no project record of the workspace, is no
        # label: neither on a request about the item nor on one naming it in the path.
        with api.db() as conn:
            conn.execute(
                "INSERT INTO sortyard.item (workspace_id, id, project_id, title, risk_tier)"
                " VALUES (%s, 'STORED-1', 'stored-only', 't', 'low')",
                [WS],
            )
        api.ws("GET", "/items/STORED-1", "viewer")
        api.ws("GET", "/projects/stored-only/queue", "viewer")
        # Nor is a request about no one project labelled with a project its body names.
        unrelated = api.ws("GET", "/item-projects", "viewer", {"project_id": "proj-b"})
        assert unrelated.status == 200
        # Another workspace's token is refused before any project is looked up for it: the
        # denied item's project is in no series and no span.
        theirs = role_binding("rb-theirs", "operator", "op-theirs", "admin")
        theirs["workspace_id"] = OTHER_WS
        with api.db() as conn:
            conn.execute("INSERT INTO sortyard.role_binding (doc) VALUES (%s)", [Jsonb(theirs)])
            foreign = auth.issue_operator_token(conn, "rb-theirs").token
        denied = api.call("GET", f"/v1/workspaces/{WS}/items/{ITEM}", token=foreign)
        assert denied.status == 403
        # So is a token of this workspace confined to another project, refused by the handler.
        confined = role_binding("rb-confined", "operator", "op-confined", "viewer")
        confined["scope"] = {"kind": "project", "ref": "proj-b"}
        with api.db() as conn:
            conn.execute("INSERT INTO sortyard.role_binding (doc) VALUES (%s)", [Jsonb(confined)])
            scoped = auth.issue_operator_token(conn, "rb-confined").token
        out_of_scope = api.call("GET", f"/v1/workspaces/{WS}/items/{ITEM}", token=scoped)
        assert out_of_scope.status == 403
        # And its request refused before the handler checked its scope (a body it cannot
        # read) is labelled by no project either: the item's project is not looked up.
        writer = role_binding("rb-confined-op", "operator", "op-confined-op", "operator")
        writer["scope"] = {"kind": "project", "ref": "proj-b"}
        with api.db() as conn:
            conn.execute("INSERT INTO sortyard.role_binding (doc) VALUES (%s)", [Jsonb(writer)])
            scoped_writer = auth.issue_operator_token(conn, "rb-confined-op").token
        unreadable = api.call(
            "POST",
            f"/v1/workspaces/{WS}/items/{ITEM}/requests",
            body={},
            token=scoped_writer,
            content_type="text/plain",
        )
        assert 400 <= unreadable.status < 500 and unreadable.status not in (401, 403)
        # An unauthenticated caller's trace context is not honoured: its span joins no trace.
        anonymous = urllib.request.Request(
            api.base + f"/v1/workspaces/{WS}/projects/proj-a/queue",
            headers={"traceparent": caller},
        )
        with pytest.raises(urllib.error.HTTPError) as unauthenticated:
            urllib.request.urlopen(anonymous, timeout=5)
        assert unauthenticated.value.code == 401
        request = urllib.request.Request(
            api.base + f"/v1/workspaces/{WS}/projects/proj-a/queue",
            headers={"Authorization": f"Bearer {api.tokens['viewer']}", "traceparent": caller},
        )
        with urllib.request.urlopen(request, timeout=5) as reply:
            assert reply.status == 200
        with pytest.raises(urllib.error.HTTPError) as unscraped:
            urllib.request.urlopen(api.base + "/metrics", timeout=5)
        assert unscraped.value.code == 401
        with scrape(api.base) as reply:
            assert reply.headers["Content-Type"].startswith("text/plain; version=0.0.4")
            text = reply.read().decode()
        series = 'operation="getProjectQueue",project="proj-a"'
        assert f'sortyard_api_requests_total{{{series},status="200"}} 2' in text
        assert 'operation="getProjectQueue",project="",status="401"} 5' in text
        assert f"sortyard_api_request_duration_seconds_count{{{series}}} 2" in text
        assert "made-up" not in text and "invented" not in text
        assert "stored-only" not in text
        assert 'operation="getItem",project="proj-a",status="200"} 2' in text
        assert 'operation="getItem",project="proj-b"' not in text
        assert 'operation="listItemProjects",project="",status="200"} 1' in text
        assert 'project="proj-b"' not in text
        assert 'operation="getItem",project="",status="403"} 2' in text
        assert 'project="proj-a",status="403"' not in text
        assert f'operation="requestItemChange",project="",status="{unreadable.status}"}} 1' in text
        assert 'operation="requestItemChange",project="proj-a"' not in text
        assert f'operation="admitItem",project="proj-a",status="{refused.status}"}} 1' in text

        # One span per request; the caller's trace context is linked, never joined: an
        # authorized caller places no span in a trace it names (another workspace's item's).
        (tracer,) = [t for t in made if t.service == "sortyard-api"]
        spans = tracer.spans()
        assert sum(1 for s in spans if s["name"] == "getProjectQueue") == 11
        assert not any(s["traceId"] == "1" * 32 for s in spans)
        callers = telemetry.trace_id("api-caller", WS, "1" * 32)
        assert sum(1 for s in spans if s["name"] in ("getItem", "admitItem")) == 6
        stored = {"key": "sortyard.project", "value": {"stringValue": "stored-only"}}
        assert all(stored not in s["attributes"] for s in spans)
        proj_b = {"key": "sortyard.project", "value": {"stringValue": "proj-b"}}
        assert all(proj_b not in s["attributes"] for s in spans)
        refusals = [
            s
            for s in spans
            if {"key": "http.response.status_code", "value": {"intValue": "403"}} in s["attributes"]
        ]
        assert len(refusals) == 2
        for refusal in refusals:
            assert all(a["key"] != "sortyard.project" for a in refusal["attributes"])
        assert not any(s.get("parentSpanId") == "2" * 16 for s in spans)
        (joined,) = [s for s in spans if s["traceId"] == callers]
        assert joined["links"] == [{"traceId": "1" * 32, "spanId": "2" * 16}]
        assert "parentSpanId" not in joined and joined["name"] == "getProjectQueue"
        assert joined["kind"] == 2
        attributes = {a["key"]: a["value"] for a in joined["attributes"]}
        assert attributes["http.response.status_code"] == {"intValue": "200"}
        assert attributes["sortyard.project"] == {"stringValue": "proj-a"}


# The kernel's accounting against a ledger and a cluster it is handed, one fault at a time.


class FakeLedger:
    """What the telemetry reads: run rows by (item, sequence), the item's project and lane,
    and the state each dispatch was made in."""

    def __init__(self) -> None:
        self.runs: dict[tuple[str, int], datetime] = {}
        # What each run row holds (state, from_state, cause), when not a withdrawal.
        self.held: dict[tuple[str, int], tuple[str, str | None, str]] = {}
        self.stages: dict[int, str] = {}
        # The outcome and default each run row's Event holds, when any.
        self.facts: dict[tuple[str, int], tuple[str | None, str | None]] = {}
        # sortyard.transition_counted: the highest sequence of each item claimed for counting.
        self.counted: dict[str, int] = {}
        # sortyard.job_counted: the Jobs claimed as counted ended.
        self.jobs_counted: set[tuple[str, str]] = set()
        # Its rows owed (counted false): a cleanup's Jobs listed ended, not yet counted.
        self.jobs_owed: dict[tuple[str, str], tuple[Any, ...]] = {}
        self._claiming = threading.Lock()

    def __call__(self) -> FakeLedger:
        return self

    def __enter__(self) -> FakeLedger:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def execute(self, sql: str, params: Any = ()) -> _Row:
        row: tuple[Any, ...] | None = None
        if "item_spec" in sql:
            row = ("proj-a", "walwarden")
        elif "r.sequence - 1" in sql:
            _, item, sequence = params
            if (item, sequence) in self.runs:
                held = self.held.get((item, sequence), ("withdrawn", "building", "decision"))
                entered, since = self.runs[(item, sequence)], self.runs.get((item, sequence - 1))
                row = (*held, entered, since, *self.facts.get((item, sequence), (None, None)))
        elif "coalesce(c.sequence" in sql:  # the transitions not yet counted
            pending = [
                ("ws-a", item, sequence)
                for item, sequence in sorted(self.runs)
                if sequence > self.counted.get(item, 0)
            ]
            return _Row(None, pending[: params[0]])
        elif "job_counted" in sql and "counted)" in sql:  # a cleanup's Job, owed (or counted)
            with self._claiming:
                key = tuple(params[:2])
                if key not in self.jobs_counted and key not in self.jobs_owed:
                    if len(params) > 6 and params[6]:
                        self.jobs_counted.add(key)
                    else:
                        self.jobs_owed[key] = tuple(params[:6])
        elif "job_counted WHERE NOT counted" in sql:  # the Jobs owed
            with self._claiming:
                return _Row(None, list(self.jobs_owed.values())[: params[0]])
        elif "job_counted" in sql:
            key = tuple(params[3:])
            with self._claiming:
                if key not in self.jobs_counted:
                    self.jobs_counted.add(key)
                    self.jobs_owed.pop(key, None)
                    row = (key[1],)
        elif "transition_counted" in sql:
            _, item, sequence = params
            with self._claiming:
                if self.counted.get(item, 0) < sequence:
                    self.counted[item] = sequence
                    row = (sequence,)
        elif "dispatch = %s" in sql:
            stage = self.stages.get(params[2])
            row = None if stage is None else (stage,)
        return _Row(row)


class _Row:
    def __init__(
        self, row: tuple[Any, ...] | None, rows: list[tuple[Any, ...]] | None = None
    ) -> None:
        self._row, self._rows = row, rows or []

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class FakeJobs:
    def __init__(self) -> None:
        self.jobs: dict[str, JobStatus] = {}
        self.refuse_secret = False
        self.secrets_deleted: list[str] = []
        self.secrets: set[str] = set()

    def launch(self, job: Any, *, brief: Any, token: Any, stamp: str) -> bool:
        name = job["metadata"]["name"]
        created = name not in self.jobs
        self.jobs.setdefault(name, JobStatus(RUNNING))
        if self.refuse_secret:
            raise JobsError("POST secrets answered 422")
        self.secrets.add(name)
        return created

    def secret_minted(self, name: str) -> str | None:
        return "" if name in self.secrets else None

    def status(self, name: str) -> JobStatus | None:
        return self.jobs.get(name)

    def earlier(self, item: str, dispatch: int) -> list[str]:
        mine = [n for n in self.jobs if n.startswith(f"sy-{item}-")]
        return [n for n in mine if int(n.split("-")[2]) < dispatch]

    def earlier_listed(self, item: str, dispatch: int) -> list[tuple[str, JobStatus | None]]:
        listed = [(n, self.jobs.get(n)) for n in self.earlier(item, dispatch)]
        return [(n, None if s is None or s.phase == RUNNING else s) for n, s in listed]

    def delete(self, name: str) -> None:
        self.delete_secret(name)
        self.delete_job(name)

    def delete_job(self, name: str) -> None:
        self.jobs.pop(name, None)

    def delete_earlier(self, item: str, dispatch: int) -> None:
        for name in self.earlier(item, dispatch):
            self.delete(name)

    def delete_secret(self, name: str) -> None:
        self.secrets_deleted.append(name)
        self.secrets.discard(name)


def _transition(sequence: int, at: datetime, **more: Any) -> dict[str, Any]:
    return {
        "tenant": "ws-a",
        "item": "ITEM-9",
        "sequence": sequence,
        "state": "withdrawn",
        "from_state": "building",
        "cause": "decision",
        "entered_at": at.isoformat(),
        **more,
    }


def test_a_transition_is_counted_once_when_its_record_step_fails_after_it_landed() -> None:
    telemetry, ledger = KernelTelemetry(), FakeLedger()
    connect: Any = ledger
    start = datetime(2026, 12, 5, tzinfo=UTC)
    ledger.runs[("ITEM-9", 4)] = start
    attempts: list[int] = []

    def record(transition: Any) -> None:
        attempts.append(1)
        ledger.runs[("ITEM-9", 5)] = start + timedelta(seconds=90)  # committed, every time
        if len(attempts) == 1:
            raise JobsError("DELETE jobs answered 503")  # then the Job cleanup fails

    wrapped = telemetry._record(record, connect)
    moved = _transition(5, start + timedelta(seconds=90))
    with pytest.raises(JobsError):
        wrapped(moved)
    wrapped(moved)  # the engine's retry
    threads = [threading.Thread(target=wrapped, args=(moved,)) for _ in range(4)]
    for thread in threads:  # overlapping attempts
        thread.start()
    for thread in threads:
        thread.join()
    assert telemetry.transitions.value(**WHERE, from_state="building", state="withdrawn") == 1
    assert telemetry.time_in_state.count(**WHERE, state="building") == 1
    assert telemetry.time_in_state.sum(**WHERE) == 90
    assert len(telemetry.tracer.spans()) == 1
    # A kernel restarted after it counted (its own counts start at zero) finds it claimed.
    restarted = KernelTelemetry()
    restarted._record(record, connect)(moved)
    assert restarted.transitions.value(state="withdrawn") == 0
    assert restarted.tracer.spans() == []

    # A step that failed before it landed counts nothing, and its retry counts it.
    def refused(transition: Any) -> None:
        raise RuntimeError("database away")

    with pytest.raises(RuntimeError):
        telemetry._record(refused, connect)(_transition(6, start, state="merged"))
    assert telemetry.transitions.value(state="merged") == 0


def test_of_overlapping_attempts_at_one_sequence_the_one_the_ledger_holds_is_counted() -> None:
    telemetry, ledger = KernelTelemetry(), FakeLedger()
    connect: Any = ledger
    start = datetime(2026, 12, 5, tzinfo=UTC)
    ledger.runs[("ITEM-9", 4)] = start
    ledger.runs[("ITEM-9", 5)] = start + timedelta(seconds=30)
    ledger.held[("ITEM-9", 5)] = ("fixing", "building", "outcome")  # the other attempt's

    def lost(transition: Any) -> None:  # this attempt's write is refused: 5 is recorded
        raise RuntimeError("transition 5 of ITEM-9 is already recorded")

    with pytest.raises(RuntimeError):
        telemetry._record(lost, connect)(
            _transition(5, start + timedelta(seconds=90), outcome="withdrew")
        )
    assert telemetry.transitions.value(state="withdrawn") == 0
    assert telemetry.transitions.value(**WHERE, from_state="building", state="fixing") == 1
    assert telemetry.time_in_state.sum(**WHERE, state="building") == 30
    (span,) = telemetry.tracer.spans()
    attributes = {a["key"]: a["value"] for a in span["attributes"]}
    assert attributes["sortyard.next_state"] == {"stringValue": "fixing"}
    assert attributes.get("sortyard.outcome") != {"stringValue": "withdrew"}


def test_a_dispatch_whose_first_launch_failed_after_creating_the_job_is_counted_on_retry() -> None:
    telemetry, ledger, jobs = KernelTelemetry(), FakeLedger(), FakeJobs()
    connect: Any = ledger
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    job = {"metadata": {"name": f"sy-{item_label('ws-a', 'ITEM-9')}-3"}}

    def dispatch(stay: Any) -> None:
        counted.launch(job, brief="{}", token=lambda: "t", stamp="0")

    owner = telemetry._owner("worker-launcher", dispatch, connect)
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "building", "dispatch": 3}
    jobs.refuse_secret = True
    with pytest.raises(JobsError):
        owner(stay)  # the Job was made, its Secret refused
    jobs.refuse_secret = False
    owner(stay)  # the retry completes it: launch answers False, the Job was there
    owner(stay)  # and a retry after that counts nothing more
    assert telemetry.settled(5)
    assert telemetry.dispatches.value(**WHERE, stage="building") == 1


def test_a_job_that_failed_unobserved_is_counted_when_the_kernel_deletes_it() -> None:
    telemetry, ledger, jobs = KernelTelemetry(), FakeLedger(), FakeJobs()
    connect: Any = ledger
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    label = item_label("ws-a", "ITEM-9")
    ledger.stages[3] = "building"
    # The stay's limit passed before any look saw the cluster fail its Job.
    jobs.jobs[f"sy-{label}-3"] = JobStatus(FAILED, reason="DeadlineExceeded")
    start = datetime(2026, 12, 5, tzinfo=UTC)
    ledger.runs[("ITEM-9", 5)] = start

    def record(transition: Any) -> None:  # the withdrawal's cleanup
        counted.delete_earlier(label, 2**31)

    telemetry._record(record, connect)(_transition(5, start))
    assert telemetry.settled(5)
    assert not jobs.jobs
    assert (
        telemetry.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="DeadlineExceeded"
        )
        == 1
    )


def test_a_job_that_failed_unobserved_is_counted_when_the_next_dispatch_deletes_it() -> None:
    telemetry, ledger, jobs = KernelTelemetry(), FakeLedger(), FakeJobs()
    connect: Any = ledger
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    label = item_label("ws-a", "ITEM-9")
    ledger.stages[3] = "building"
    first = {"tenant": "ws-a", "item": "ITEM-9", "state": "building", "dispatch": 3}
    second = {**first, "state": "fixing", "dispatch": 4}

    def launcher(stay: Any) -> None:  # the worker's launch: earlier Jobs go, then its own
        counted.delete_earlier(label, stay["dispatch"])
        job = {"metadata": {"name": f"sy-{label}-{stay['dispatch']}"}}
        counted.launch(job, brief="{}", token=lambda: "t", stamp="0")

    owner = telemetry._owner("worker-launcher", launcher, connect)
    owner(first)
    # The stay's limit passed, then the cluster failed the Job: no look saw it end.
    jobs.jobs[f"sy-{label}-3"] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    owner(second)
    assert telemetry.settled(5)
    assert list(jobs.jobs) == [f"sy-{label}-4"]
    assert telemetry.dispatches.value(**WHERE, stage="fixing") == 1
    assert (
        telemetry.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="BackoffLimitExceeded"
        )
        == 1
    )
    assert telemetry.job_outcomes.value(stage="fixing") == 0


def test_a_failed_job_a_restarted_kernel_sees_again_is_counted_once() -> None:
    ledger = FakeLedger()
    connect: Any = ledger
    name = f"sy-{item_label('ws-a', 'ITEM-9')}-3"
    ledger.stages[3] = "building"
    jobs = FakeJobs()
    jobs.jobs[name] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 4}
    first, restarted = KernelTelemetry(), KernelTelemetry()
    for kernel in (first, restarted):
        counted = kernel.jobs(jobs)  # type: ignore[arg-type]
        kernel._owner("worker-observer", lambda s, c=counted: c.status(name), connect)(stay)
        assert kernel.settled(5)
    assert first.job_outcomes.value(**WHERE, outcome="failed") == 1
    # The Job is still there, read again by the kernel that came after: counted by neither.
    assert restarted.job_outcomes.value(outcome="failed") == 0
    assert ledger.jobs_counted == {("ws-a", name)}


class _CommitSeen(FakeLedger):
    """A ledger noting, at each commit, how many failed Jobs the kernel had counted then."""

    def __init__(self, telemetry: KernelTelemetry) -> None:
        super().__init__()
        self.telemetry = telemetry
        self.at_commit: list[tuple[int, float]] = []

    def __exit__(self, *exc: object) -> None:
        if exc[0] is None:
            counted = self.telemetry.job_outcomes.value(outcome="failed")
            self.at_commit.append((len(self.jobs_counted), counted))


def test_an_ended_job_is_counted_before_its_claim_commits() -> None:
    telemetry = KernelTelemetry()
    ledger = _CommitSeen(telemetry)
    connect: Any = ledger
    name = f"sy-{item_label('ws-a', 'ITEM-9')}-3"
    ledger.stages[3] = "building"
    jobs = FakeJobs()
    jobs.jobs[name] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 4}
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    telemetry._owner("worker-observer", lambda s: counted.status(name), connect)(stay)  # type: ignore[arg-type]
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(**WHERE, outcome="failed") == 1
    # The commit that made the claim durable came after its count, never before it: a kernel
    # stopped in between leaves the Job unclaimed, to be counted when it is seen again.
    assert (1, 1) in ledger.at_commit
    assert all(count == 1 for claims, count in ledger.at_commit if claims)


def test_a_failed_job_is_counted_from_its_own_conditions_when_its_full_status_is_unread() -> None:
    telemetry, ledger = KernelTelemetry(), FakeLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    ledger.stages[3] = "building"
    failed = {"type": "Failed", "status": "True", "reason": "DeadlineExceeded"}

    class PodsAway(FakeJobs):
        """The Job reads, its pods (where the full status is) do not."""

        def status(self, name: str) -> JobStatus | None:
            raise JobsError("GET pods answered 503")

        def get(self, name: str) -> dict[str, Any] | None:
            if name not in self.jobs:
                return None
            return {"metadata": {"name": name}, "status": {"conditions": [failed]}}

    jobs = PodsAway()
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 4}
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 4), connect)(stay)
    assert telemetry.settled(5)
    assert not jobs.jobs
    assert (
        telemetry.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="DeadlineExceeded"
        )
        == 1
    )


def test_a_job_its_cleanup_lists_as_failed_is_counted_with_its_reason_though_no_read_is_back() -> (
    None
):
    """The stay timed out before any look saw the Job fail; the next dispatch's cleanup lists
    it failed. Its every read fails: its failure and the cluster's reason are counted all
    the same, from the listing, once, and the Job goes."""
    label = item_label("ws-a", "ITEM-9")
    failed, running = f"sy-{label}-3", f"sy-{label}-4"

    class ListsOnly(FakeJobs):
        """The cluster lists the item's Jobs, with their conditions, but answers no read."""

        def earlier_listed(self, item: str, dispatch: int) -> list[tuple[str, Any]]:
            names = self.earlier(item, dispatch)
            return [(n, None if self.jobs[n].phase == RUNNING else self.jobs[n]) for n in names]

        def status(self, name: str) -> JobStatus | None:
            raise JobsError("GET pods answered 503")

        def get(self, name: str) -> dict[str, Any] | None:
            raise JobsError("GET job answered 503")

    telemetry, ledger, jobs = KernelTelemetry(), FakeLedger(), ListsOnly()
    connect: Any = ledger
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    ledger.stages[3] = "building"
    jobs.jobs[failed] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    jobs.jobs[running] = JobStatus(RUNNING)

    def launcher(stay: Any, counted: Any = counted) -> None:
        counted.delete_earlier(label, stay["dispatch"])

    owner = telemetry._owner("worker-launcher", launcher, connect)
    owner({"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5})
    assert telemetry.settled(5)
    assert not jobs.jobs and {failed, running} <= set(jobs.secrets_deleted)
    assert (
        telemetry.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="BackoffLimitExceeded"
        )
        == 1
    )
    assert telemetry.job_outcomes.value(outcome="succeeded") == 0


def test_a_cleanup_is_the_ports_own_each_job_after_its_secret_with_no_read() -> None:
    """Telemetry adds no read to a cleanup's deletes (a stalled one would hold the revocation)
    and leaves no thread behind; a running Job is deleted beside its Secret, never after it;
    the ended Job goes last, once its outcome is owed; each Secret is deleted again after its
    Job, and the failed one is counted all the same."""
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    calls: list[tuple[str, str]] = []
    names = [f"sy-{label}-{n}" for n in (1, 2, 3)]

    class Recording(FakeJobs):
        def status(self, name: str) -> JobStatus | None:
            raise AssertionError("a cleanup reads no Job")

        def get(self, name: str) -> dict[str, Any] | None:
            raise AssertionError("a cleanup reads no Job")

        def secret_minted(self, name: str) -> str | None:
            raise AssertionError("a cleanup reads no Secret")

        def delete_secret(self, name: str) -> None:
            calls.append(("secret", name))
            super().delete_secret(name)

        def delete_job(self, name: str) -> None:
            calls.append(("job", name))
            super().delete_job(name)

    jobs = Recording()
    for name in names:
        jobs.jobs[name] = JobStatus(RUNNING)
        jobs.secrets.add(name)
    jobs.jobs[names[0]] = JobStatus(FAILED, reason="DeadlineExceeded")
    before = threading.active_count()
    telemetry.jobs(jobs).delete_earlier(label, 4)  # type: ignore[arg-type]
    one, two, three = names
    for running in (two, three):  # a running Job deleted beside its Secret, which goes again
        own = [c for c in calls if c[1] == running]
        assert sorted(own) == [("job", running), ("secret", running), ("secret", running)]
        assert own[-1] == ("secret", running)  # deleted again once the Job's delete is tried
    assert [c for c in calls if c[1] == one] == [("secret", one), ("job", one), ("secret", one)]
    # The ended Job (which runs nothing) goes once every Secret's first delete is tried.
    assert all(calls.index(("job", one)) > calls.index(("secret", name)) for name in names)
    assert not jobs.jobs and not jobs.secrets
    assert threading.active_count() <= before + 1  # the labeller at most
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1


@pytest.mark.parametrize("stalled_call", ["job", "secret"])
def test_a_stalled_delete_of_one_job_holds_no_other_jobs_secret_or_cancellation(
    stalled_call: str,
) -> None:
    """Each Job's deletes run apart from every other Job's: while one Job's delete (its
    ConfigMap's, say) stalls, the next Job's Secret is revoked and that Job deleted; while one
    Secret's delete stalls, the next running Job is cancelled all the same."""
    label = item_label("ws-a", "ITEM-9")
    one, two = (f"sy-{label}-{n}" for n in (1, 2))
    release, reached = threading.Event(), threading.Event()

    class Stalling(FakeJobs):
        def delete_job(self, name: str) -> None:
            if name == one and stalled_call == "job":
                reached.set()
                assert release.wait(5)
            super().delete_job(name)

        def delete_secret(self, name: str) -> None:
            if name == one and stalled_call == "secret" and not reached.is_set():
                reached.set()
                assert release.wait(5)
            super().delete_secret(name)

    jobs = Stalling()
    for name in (one, two):
        jobs.jobs[name] = JobStatus(RUNNING)
        jobs.secrets.add(name)
    cleanup = threading.Thread(
        target=KernelTelemetry().jobs(jobs).delete_earlier,  # type: ignore[arg-type]
        args=(label, 4),
    )
    cleanup.start()
    try:
        assert reached.wait(5)
        deadline = time.monotonic() + 5
        while (two in jobs.secrets or two in jobs.jobs) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert two not in jobs.secrets, stalled_call  # revoked while the other stalls
        assert two not in jobs.jobs, stalled_call  # and cancelled
    finally:
        release.set()
        cleanup.join(5)
    assert not cleanup.is_alive()
    assert not jobs.jobs and not jobs.secrets


@pytest.mark.parametrize("starts", [None, 0, 1])
def test_a_cleanup_of_many_jobs_starts_bounded_threads_and_survives_none_to_start(
    monkeypatch: pytest.MonkeyPatch, starts: int | None
) -> None:
    """A cleanup listing many Jobs deletes them on a bounded number of threads, never one per
    Job; one whose threads cannot start (a resource limit) still deletes every Job and Secret
    on those that did start and on its own."""
    from sortyard.services import kernel_telemetry

    label = item_label("ws-a", "ITEM-9")
    jobs = FakeJobs()
    names = [f"sy-{label}-{n}" for n in range(1, 101)]
    for name in names:
        jobs.jobs[name] = JobStatus(RUNNING)
        jobs.secrets.add(name)
    started: list[str] = []
    peak = [0]
    real_start = threading.Thread.start

    def start(thread: threading.Thread) -> None:
        if thread.name == "job-delete":
            if starts is not None and len(started) >= starts:
                raise RuntimeError("can't start new thread")
            started.append(thread.name)
        real_start(thread)

    delete_secret = jobs.delete_secret

    def counting_delete_secret(name: str) -> None:
        peak[0] = max(peak[0], threading.active_count())
        delete_secret(name)

    jobs.delete_secret = counting_delete_secret  # type: ignore[method-assign]
    monkeypatch.setattr(threading.Thread, "start", start)
    before = threading.active_count()
    KernelTelemetry().jobs(jobs).delete_earlier(label, 200)  # type: ignore[arg-type]
    assert not jobs.jobs and not jobs.secrets
    assert len(started) < kernel_telemetry._DELETERS
    assert peak[0] <= before + kernel_telemetry._DELETERS + 1  # the labeller at most beside


@pytest.mark.parametrize("stalled_call", ["job", "configmap"])
def test_job_deletes_stalled_on_every_thread_hold_no_secret_revocation(stalled_call: str) -> None:
    """Job (or ConfigMap) deletes that stall on more Jobs than a cleanup has threads hold no
    Secret's delete: Secrets are deleted on threads of their own."""
    from sortyard.services import kernel_telemetry

    label = item_label("ws-a", "ITEM-9")
    names = [f"sy-{label}-{n}" for n in range(1, kernel_telemetry._DELETERS * 2 + 1)]
    release = threading.Event()
    stalled: list[str] = []

    class Stalling(FakeJobs):
        def delete_job(self, name: str) -> None:
            if stalled_call == "job":
                stalled.append(name)
                assert release.wait(10)
            super().delete_job(name)
            if stalled_call == "configmap":  # the port deletes the ConfigMap after the Job
                stalled.append(name)
                assert release.wait(10)

    jobs = Stalling()
    for name in names:
        jobs.jobs[name] = JobStatus(RUNNING)
        jobs.secrets.add(name)
    cleanup = threading.Thread(
        target=KernelTelemetry().jobs(jobs).delete_earlier,  # type: ignore[arg-type]
        args=(label, 40),
    )
    cleanup.start()
    try:
        deadline = time.monotonic() + 5
        while jobs.secrets and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not jobs.secrets  # every Secret revoked while the Job deletes stall
        assert stalled  # and they do stall
    finally:
        release.set()
        cleanup.join(10)
    assert not cleanup.is_alive()
    assert not jobs.jobs and not jobs.secrets


def test_secret_deletes_stalled_on_every_thread_hold_no_running_jobs_cancellation() -> None:
    """Secret deletes that stall on more Jobs than a cleanup has Secret threads hold no running
    Job's delete: each running Job is cancelled beside its Secret's delete, never after it."""
    from sortyard.services import kernel_telemetry

    label = item_label("ws-a", "ITEM-9")
    names = [f"sy-{label}-{n}" for n in range(1, kernel_telemetry._DELETERS * 2 + 1)]
    release = threading.Event()
    stalled: list[str] = []

    class Stalling(FakeJobs):
        def delete_secret(self, name: str) -> None:
            stalled.append(name)
            assert release.wait(10)
            super().delete_secret(name)

    jobs = Stalling()
    for name in names:
        jobs.jobs[name] = JobStatus(RUNNING)
        jobs.secrets.add(name)
    cleanup = threading.Thread(
        target=KernelTelemetry().jobs(jobs).delete_earlier,  # type: ignore[arg-type]
        args=(label, 40),
    )
    cleanup.start()
    try:
        deadline = time.monotonic() + 5
        while jobs.jobs and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not jobs.jobs  # every running Job cancelled while the Secret deletes stall
        assert stalled and len(jobs.secrets) == len(names)  # and they do stall
    finally:
        release.set()
        cleanup.join(10)
    assert not cleanup.is_alive()
    assert not jobs.jobs and not jobs.secrets


def test_a_stalled_job_delete_whose_secret_delete_failed_holds_no_ended_jobs_outcome() -> None:
    """A running Job whose Secret's delete fails is still cancelled; that Job's delete (its
    ConfigMap's, say) stalling holds no ended Job's outcome: it is written owed and the ended
    Job deleted while the stall lasts, and the cleanup still fails once the stall ends."""
    label = item_label("ws-a", "ITEM-9")
    running, ended = f"sy-{label}-1", f"sy-{label}-2"
    release = threading.Event()

    class Stalling(FakeJobs):
        def delete_secret(self, name: str) -> None:
            if name == running:
                raise JobsError("DELETE secrets answered 503")
            super().delete_secret(name)

        def delete_job(self, name: str) -> None:
            if name == running:
                assert release.wait(10)
            super().delete_job(name)

    telemetry, jobs = KernelTelemetry(), Stalling()
    jobs.jobs[running] = JobStatus(RUNNING)
    jobs.jobs[ended] = JobStatus(FAILED, reason="DeadlineExceeded")
    jobs.secrets.update((running, ended))
    errors: list[Exception] = []

    def cleanup() -> None:
        try:
            telemetry.jobs(jobs).delete_earlier(label, 6)  # type: ignore[arg-type]
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=cleanup)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while ended in jobs.jobs and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ended not in jobs.jobs and running in jobs.jobs  # owed and deleted meanwhile
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    assert errors and isinstance(errors[0], JobsError)
    assert not jobs.jobs
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1


def test_a_cleanup_with_no_delete_threads_revokes_every_secret_and_owes_before_a_stalled_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no delete thread can start, the calling thread runs every Secret's delete before
    any Job's, and the ended Jobs' owed write is under way before either: a running Job's
    delete that stalls there holds no Secret's revocation and no ended Job's outcome."""
    label = item_label("ws-a", "ITEM-9")
    running, ended, other = (f"sy-{label}-{n}" for n in (1, 2, 3))
    release = threading.Event()
    stalled = threading.Event()

    class Stalling(FakeJobs):
        def delete_job(self, name: str) -> None:
            if name == running:
                stalled.set()
                assert release.wait(10)
            super().delete_job(name)

    telemetry, jobs = KernelTelemetry(), Stalling()
    jobs.jobs[running] = JobStatus(RUNNING)
    jobs.jobs[other] = JobStatus(RUNNING)
    jobs.jobs[ended] = JobStatus(FAILED, reason="DeadlineExceeded")
    jobs.secrets |= {running, ended, other}
    real_start = threading.Thread.start
    refused: list[threading.Thread] = []

    def start(thread: threading.Thread) -> None:
        if thread.name == "job-delete":
            refused.append(thread)
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    begun: list[set[str]] = []
    begin = telemetry.owe_begin

    def begin_checking(listed: Any) -> Any:
        begun.append(set(jobs.jobs))
        return begin(listed)

    telemetry.owe_begin = begin_checking  # type: ignore[method-assign, assignment]
    thread = threading.Thread(
        target=telemetry.jobs(jobs).delete_earlier,  # type: ignore[arg-type]
        args=(label, 6),
    )
    real_start(thread)
    try:
        assert stalled.wait(5)
        assert refused  # no delete thread started
        assert not jobs.secrets  # every Secret revoked before the stalled Job delete
        assert begun == [{running, ended, other}]  # the owed write began before any delete
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    assert not jobs.jobs and not jobs.secrets
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1


def test_a_cleanup_with_no_delete_threads_runs_secret_deletes_again_after_every_job_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no delete thread can start, a Job's Secret deleted again after its Job runs on the
    calling thread only after every running Job's delete: one stalled there holds no later
    Job's cancellation."""
    label = item_label("ws-a", "ITEM-9")
    names = [f"sy-{label}-{n}" for n in (1, 2, 3)]
    release = threading.Event()
    stalled = threading.Event()
    calls: dict[str, int] = {}

    class Stalling(FakeJobs):
        def delete_secret(self, name: str) -> None:
            calls[name] = calls.get(name, 0) + 1
            if calls[name] == 2:  # its delete again, after its Job's
                stalled.set()
                assert release.wait(10)
            super().delete_secret(name)

    jobs = Stalling()
    for name in names:
        jobs.jobs[name] = JobStatus(RUNNING)
        jobs.secrets.add(name)
    real_start = threading.Thread.start

    def start(thread: threading.Thread) -> None:
        if thread.name == "job-delete":
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    thread = threading.Thread(
        target=KernelTelemetry().jobs(jobs).delete_earlier,  # type: ignore[arg-type]
        args=(label, 6),
    )
    real_start(thread)
    try:
        assert stalled.wait(5)
        assert not jobs.jobs  # every running Job cancelled before the stalled Secret delete
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    assert not jobs.jobs and not jobs.secrets


def test_the_owed_writer_takes_no_thread_slot_before_the_delete_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleanup starts its delete threads before the ended Jobs' owed writer: with thread
    slots for only the delete lanes, both lanes get a thread of their own."""
    from sortyard.services import kernel_telemetry

    telemetry, jobs, label = KernelTelemetry(), FakeJobs(), item_label("ws-a", "ITEM-9")
    running, ended = f"sy-{label}-1", f"sy-{label}-2"
    jobs.jobs[running] = JobStatus(RUNNING)
    jobs.jobs[ended] = JobStatus(FAILED, reason="DeadlineExceeded")
    jobs.secrets |= {running, ended}
    real_start = threading.Thread.start
    started: list[str] = []

    def start(thread: threading.Thread) -> None:
        if thread.name in ("job-delete", "job-owe"):
            started.append(thread.name)
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "_connect": FakeLedger()}
    token = kernel_telemetry._STAY.set(stay)
    try:
        telemetry.jobs(jobs).delete_earlier(label, 6)  # type: ignore[arg-type]
    finally:
        kernel_telemetry._STAY.reset(token)
    assert started[:2] == ["job-delete", "job-delete"]
    assert "job-owe" in started
    assert not jobs.jobs and not jobs.secrets


def test_a_secret_a_launch_retry_puts_back_during_a_cleanup_is_deleted_after_its_job() -> None:
    """A launch retry that puts a Job's Secret back after the cleanup revoked it (while the
    ended Jobs' outcomes are written, here) leaves no Secret behind: each Job's Secret is
    deleted again once its Job's delete is tried."""
    label = item_label("ws-a", "ITEM-9")
    ended, running = (f"sy-{label}-{n}" for n in (1, 2))
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[ended] = JobStatus(FAILED, reason="DeadlineExceeded")
    jobs.jobs[running] = JobStatus(RUNNING)
    jobs.secrets |= {ended, running}
    begin = telemetry.owe_begin

    def owe_while_retried(listed: Any) -> Any:
        finish = begin(listed)

        def retried() -> bool:
            jobs.secrets |= {ended, running}  # a concurrent launch retry put them back
            return finish()

        return retried

    telemetry.owe_begin = owe_while_retried  # type: ignore[method-assign,assignment]
    telemetry.jobs(jobs).delete_earlier(label, 4)  # type: ignore[arg-type]
    assert not jobs.jobs
    assert ended not in jobs.secrets
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1


def test_each_secret_of_a_cleanup_is_deleted_before_and_after_its_job() -> None:
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    jobs = FakeJobs()
    names = [f"sy-{label}-{n}" for n in (1, 2)]
    for name in names:
        jobs.jobs[name] = JobStatus(SUCCEEDED)
    telemetry.jobs(jobs).delete_earlier(label, 4)  # type: ignore[arg-type]
    assert not jobs.jobs
    assert sorted(jobs.secrets_deleted) == sorted(names * 2)


def test_a_job_that_fails_after_its_stay_timed_out_is_counted_before_the_cluster_removes_it() -> (
    None
):
    now = [0.0]
    telemetry, ledger, jobs = KernelTelemetry(clock=lambda: now[0]), FakeLedger(), FakeJobs()
    connect: Any = ledger
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "building", "dispatch": 3}
    job = {"metadata": {"name": name}}
    telemetry._owner(
        "worker-launcher",
        _launching(counted, job),
        connect,
    )(stay)
    # The stay's limit passes and the item waits elsewhere; no look reads this Job again.
    elsewhere = {"tenant": "ws-b", "item": "OTHER", "state": "reviewing"}
    look = telemetry._owner("look:reviewer", lambda s: None, connect)
    look(elsewhere)  # before the sweep is due: the running Job is not read
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    now[0] += 61
    look(elsewhere)  # the sweep reads it, as of the stay that launched it
    telemetry.swept(5)
    del jobs.jobs[name]  # then the cluster's ttlSecondsAfterFinished removes it
    now[0] += 61
    look(elsewhere)
    telemetry.swept(5)
    assert telemetry.settled(5)  # its labels read on the labelling thread
    assert (
        telemetry.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="DeadlineExceeded"
        )
        == 1
    )


def test_a_job_whose_stay_timed_out_is_swept_though_no_call_or_look_comes_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "SWEEP_SECONDS", 0.05)
    telemetry, ledger, jobs = KernelTelemetry(), FakeLedger(), FakeJobs()
    connect: Any = ledger
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    name = f"sy-{item_label('ws-a', 'ITEM-9')}-3"
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "building", "dispatch": 3}
    telemetry._owner("worker-launcher", _launching(counted, {"metadata": {"name": name}}), connect)(
        stay
    )
    # Its stay times out and the item waits where nothing calls: no owner call, no look.
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and telemetry.job_outcomes.value(outcome="failed") == 0:
        time.sleep(0.02)
        telemetry.settled(1)
    del jobs.jobs[name]  # then the cluster's ttlSecondsAfterFinished removes it
    assert (
        telemetry.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="DeadlineExceeded"
        )
        == 1
    )


def test_a_job_launched_before_the_kernel_restarted_is_swept_once_a_look_read_it_running() -> None:
    now = [0.0]
    # A restarted kernel: this process launched nothing.
    telemetry, ledger, jobs = KernelTelemetry(clock=lambda: now[0]), FakeLedger(), FakeJobs()
    connect: Any = ledger
    ledger.stages[3] = "building"
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    name = f"sy-{item_label('ws-a', 'ITEM-9')}-3"
    jobs.jobs[name] = JobStatus(RUNNING)
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "building", "dispatch": 3}

    def look(s: Any) -> None:
        counted.status(name)  # the observer's look reads it running

    telemetry._owner("look:worker", look, connect)(stay)
    # Its stay times out; the Job fails and is read again by the sweep only.
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    now[0] += 61
    telemetry.sweep()
    del jobs.jobs[name]
    assert telemetry.settled(5)
    assert (
        telemetry.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="DeadlineExceeded"
        )
        == 1
    )


def test_a_look_does_not_wait_on_the_sweep_of_the_open_jobs() -> None:
    now = [0.0]
    telemetry, ledger = KernelTelemetry(clock=lambda: now[0]), FakeLedger()
    connect: Any = ledger
    reading, release = threading.Event(), threading.Event()
    held: list[bool] = []  # whether the sweep was let go (not timed out) while a look waited
    name = f"sy-{item_label('ws-a', 'ITEM-9')}-3"

    class Slow(FakeJobs):
        def status(self, job: str) -> JobStatus | None:
            if job == name and now[0] > 0:
                reading.set()
                held.append(release.wait(5))
            return super().status(job)

    jobs = Slow()
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "building", "dispatch": 3}
    telemetry._owner("worker-launcher", _launching(counted, {"metadata": {"name": name}}), connect)(
        stay
    )
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    now[0] += 61
    deleted: list[str] = []

    def secret_deleted(s: Any) -> None:
        deleted.append("secret")

    look = telemetry._owner("look:worker", secret_deleted, connect)
    look({"tenant": "ws-b", "item": "OTHER", "state": "building"})
    assert reading.wait(5)  # the sweep is reading the open Job, and is held there
    look({"tenant": "ws-b", "item": "OTHER", "state": "building"})  # the next look still runs
    assert deleted == ["secret", "secret"]
    release.set()
    telemetry.swept(5)
    assert telemetry.settled(5)  # its labels read on the labelling thread
    assert held == [True]  # the looks ran and returned while the sweep was held
    assert (
        telemetry.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="DeadlineExceeded"
        )
        == 1
    )


def test_a_job_gone_before_the_sweep_read_it_is_forgotten() -> None:
    now = [0.0]
    telemetry, ledger, jobs = KernelTelemetry(clock=lambda: now[0]), FakeLedger(), FakeJobs()
    connect: Any = ledger
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    name = f"sy-{item_label('ws-a', 'ITEM-9')}-3"
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "building", "dispatch": 3}
    job = {"metadata": {"name": name}}
    launcher = telemetry._owner(
        "worker-launcher",
        _launching(counted, job),
        connect,
    )
    launcher(stay)
    del jobs.jobs[name]
    telemetry.sweep(force=True)
    assert not telemetry._open
    assert telemetry.job_outcomes.value(stage="building") == 0


def _launching(counted: Any, job: dict[str, Any]) -> Any:
    """The worker launcher's owner call: it launches `job` and answers nothing yet."""

    def launch(stay: Any) -> None:
        counted.launch(job, brief="{}", token=lambda: "t", stamp="0")

    return launch


def test_every_secret_of_a_cleanup_goes_before_any_job_is_read_or_labelled() -> None:
    telemetry, ledger = KernelTelemetry(), FakeLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    first, second = (f"sy-{label}-{n}" for n in (1, 2))
    calls: list[tuple[str, str]] = []
    revoked = threading.Event()

    class Slow(FakeJobs):
        def status(self, name: str) -> JobStatus | None:
            revoked.wait(1)  # a read that waits: every Secret goes all the same
            calls.append(("read", name))
            return super().status(name)

        def delete_secret(self, name: str) -> None:
            calls.append(("secret", name))
            super().delete_secret(name)
            if not self.secrets & {first, second} and len(self.secrets_deleted) >= 2:
                revoked.set()

    jobs = Slow()
    jobs.jobs[first] = JobStatus(FAILED, reason="DeadlineExceeded")
    jobs.jobs[second] = JobStatus(SUCCEEDED)
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 4}
    owner = telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 4), connect)
    owner(stay)
    assert telemetry.settled(5)
    assert sorted(calls[:2]) == [("secret", first), ("secret", second)]
    assert not jobs.jobs
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1


@requires_postgres
def test_the_api_serves_no_metrics_without_a_scrape_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SORTYARD_METRICS_TOKEN", raising=False)
    for api in running_api():
        assert api.ws("GET", "/projects/proj-a/queue", "viewer").status == 200
        with pytest.raises(urllib.error.HTTPError) as unserved:
            urllib.request.urlopen(api.base + "/metrics", timeout=5)
        assert unserved.value.code == 404
        assert b"proj-a" not in unserved.value.read()


def test_an_ended_jobs_secret_goes_before_its_labels_are_read() -> None:
    """The worker reads a Job's status and, when it has ended, deletes its per-job Secret at
    once: the Job's labels (database reads) are resolved only after the call returns."""
    calls: list[tuple[str, str]] = []

    class Ledger(FakeLedger):
        def execute(self, sql: str, params: Any = ()) -> _Row:
            calls.append(("ledger", sql.split()[1]))
            return super().execute(sql, params)

    class Watched(FakeJobs):
        def delete_secret(self, name: str) -> None:
            calls.append(("secret", name))
            super().delete_secret(name)

    telemetry, ledger, jobs = KernelTelemetry(), Ledger(), Watched()
    connect: Any = ledger
    name = f"sy-{item_label('ws-a', 'ITEM-9')}-4"
    jobs.jobs[name] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    ledger.stages[4] = "building"
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]

    def observe(stay: Any) -> None:  # the worker's observe: status, then the Secret
        status = counted.status(name)
        assert status is not None and status.phase == FAILED
        assert not calls  # nothing read for the labels yet
        counted.delete_secret(name)

    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "building", "dispatch": 4}
    telemetry._owner("worker", observe, connect)(stay)
    assert telemetry.settled(5)
    assert calls[0] == ("secret", name)
    assert any(kind == "ledger" for kind, _ in calls[1:])
    assert (
        telemetry.job_outcomes.value(
            project="proj-a",
            lane="walwarden",
            stage="building",
            outcome="failed",
            reason="BackoffLimitExceeded",
        )
        == 1
    )


def test_the_kernel_serves_no_metrics_without_a_scrape_token() -> None:
    registry = Registry()
    registry.counter("sortyard_x_total", "x", ("project",)).inc(project="proj-a")
    server = serve_metrics(registry, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.server_address[1]}/metrics"
    try:
        with pytest.raises(urllib.error.HTTPError) as unserved:
            urllib.request.urlopen(url, timeout=5)
        assert unserved.value.code == 404
        assert b"proj-a" not in unserved.value.read()
    finally:
        server.shutdown()
        server.server_close()


def test_stalled_scrape_connections_are_bounded_and_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """Callers that connect and never finish a request hold at most `SCRAPE_CONNECTIONS`
    connections, each cut at its deadline; once cut, a scrape is answered again."""
    monkeypatch.setattr(telemetry, "SCRAPE_TIMEOUT", 30.0)
    monkeypatch.setattr(telemetry, "SCRAPE_DEADLINE", 1.0)
    registry = Registry()
    registry.counter("sortyard_x_total", "x").inc()
    before = threading.active_count()  # other tests' threads, in this process, not counted
    server = serve_metrics(registry, "127.0.0.1", 0, token="s3cret")
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/metrics"
    request = urllib.request.Request(url, headers={"Authorization": "Bearer s3cret"})
    stalled = [socket.create_connection(("127.0.0.1", port)) for _ in range(10)]
    try:
        for conn in stalled:
            conn.sendall(b"GET /metrics HTTP/1.1\r\n")  # and never the rest
        time.sleep(0.3)
        # The listener's own thread, and a handler and a deadline timer per held connection.
        assert threading.active_count() - before <= 1 + 2 * telemetry.SCRAPE_CONNECTIONS
        refused = 0
        for conn in stalled:
            conn.settimeout(5)
            started = time.monotonic()
            try:
                closed = conn.recv(1) == b""
            except OSError:
                closed = True
            assert closed and time.monotonic() - started < 5
            refused += 1
        assert refused == len(stalled)
        # A cut connection's slot is freed by its handler thread just after the cut reaches
        # the caller, so a scrape at once may still find none free: it is answered within moments.
        answered = None
        until = time.monotonic() + 5
        while answered is None:
            try:
                with urllib.request.urlopen(request, timeout=5) as reply:
                    answered = reply.read()
            except (ConnectionError, http.client.HTTPException, urllib.error.URLError):
                if time.monotonic() > until:
                    raise
                time.sleep(0.05)
        assert b"sortyard_x_total 1" in answered
    finally:
        for conn in stalled:
            conn.close()
        server.shutdown()
        server.server_close()


def test_a_stalled_label_read_holds_no_look() -> None:
    """A look that saw a Job end returns, and the next look (which deletes the next ended Job's
    per-job Secret) runs, while the database read of the first one's labels is stalled."""
    reading, release = threading.Event(), threading.Event()
    held: list[bool] = []

    class Stalled(FakeLedger):
        def execute(self, sql: str, params: Any = ()) -> _Row:
            reading.set()
            held.append(release.wait(5))
            return super().execute(sql, params)

    telemetry, ledger, jobs = KernelTelemetry(), Stalled(), FakeJobs()
    connect: Any = ledger
    first, second = (f"sy-{item_label('ws-a', 'ITEM-9')}-{n}" for n in (3, 4))
    jobs.jobs[first] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    jobs.jobs[second] = JobStatus(FAILED, reason="DeadlineExceeded")
    ledger.stages.update({3: "building", 4: "fixing"})
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]

    def observe(name: str) -> Any:
        def look(stay: Any) -> None:
            assert counted.status(name) is not None
            counted.delete_secret(name)

        return look

    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "building", "dispatch": 3}
    telemetry._owner("look:worker", observe(first), connect)(stay)
    assert reading.wait(5)  # the first look's labels are being read, and the read is stalled
    telemetry._owner("look:worker", observe(second), connect)({**stay, "dispatch": 4})
    assert jobs.secrets_deleted == [first, second]  # both looks returned while it was stalled
    release.set()
    assert telemetry.settled(5)
    assert held and all(held)
    assert telemetry.job_outcomes.value(**WHERE, outcome="failed") == 2
    assert telemetry.owner_calls.value(**WHERE, owner="look:worker") == 2


@pytest.mark.parametrize("step", ["launch", "record"])
def test_a_stalled_label_read_holds_no_job_of_a_cleanup_undeleted(step: str) -> None:
    """A cleanup deletes every ended Job it reads (a cancelled worker stops) while the
    database read of the first one's labels is stalled: the labels come after the call."""
    reading, release = threading.Event(), threading.Event()

    class Stalled(FakeLedger):
        def execute(self, sql: str, params: Any = ()) -> _Row:
            writes = ("transition_counted", "r.sequence - 1", "counted)", "statement_timeout")
            if not any(k in sql for k in writes):
                reading.set()  # a label read
                release.wait(5)
            return super().execute(sql, params)

    telemetry, ledger, jobs = KernelTelemetry(), Stalled(), FakeJobs()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    first, second = (f"sy-{label}-{n}" for n in (3, 4))
    jobs.jobs[first] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    jobs.jobs[second] = JobStatus(FAILED, reason="DeadlineExceeded")
    ledger.stages.update({3: "building", 4: "fixing"})
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    done = threading.Event()

    def run() -> None:
        if step == "launch":
            stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
            launcher = telemetry._owner(
                "worker-launcher", lambda s: counted.delete_earlier(label, 5), connect
            )
            launcher(stay)
        else:
            start = datetime(2026, 12, 5, tzinfo=UTC)
            ledger.runs[("ITEM-9", 5)] = start
            telemetry._record(lambda t: counted.delete_earlier(label, 2**31), connect)(
                _transition(5, start)
            )
        done.set()

    threading.Thread(target=run, daemon=True).start()
    try:
        assert reading.wait(5)  # a label read is stalled
        time.sleep(0.2)
        assert not jobs.jobs  # both Jobs deleted while it is
    finally:
        release.set()
    assert done.wait(5)
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(**WHERE, outcome="failed") == 2


def test_the_item_label_cache_keeps_only_the_items_used_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_REMEMBERED", 3)
    reads: list[str] = []

    class Rows:
        def __init__(self, item: str) -> None:
            self.item = item

        def fetchone(self) -> tuple[str, str]:
            return ("p-" + self.item, "lane")

    class Conn:
        def __enter__(self) -> Conn:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def execute(self, _sql: str, params: tuple[str, str]) -> Rows:
            reads.append(params[1])
            return Rows(params[1])

    connect: Any = Conn
    telemetry_ = KernelTelemetry(Registry())
    for n in range(10):
        assert telemetry_.where(connect, "ws", f"i{n}").project == f"p-i{n}"
    assert len(telemetry_._where) == 3
    telemetry_.where(connect, "ws", "i9")  # kept: no read
    assert reads == [f"i{n}" for n in range(10)]
    telemetry_.where(connect, "ws", "i0")  # forgotten: read again, and still right
    assert reads[-1] == "i0" and len(telemetry_._where) == 3


def test_a_failed_label_read_leaves_its_transition_unclaimed_for_the_retry() -> None:
    """The labels are read in the claim's transaction, before the claim: a transient error
    reading them rolls the claim back, and the step's retry counts the transition."""

    class Flaky(FakeLedger):
        fail = True

        def execute(self, sql: str, params: Any = ()) -> _Row:
            if "item_spec" in sql and self.fail:
                self.fail = False
                raise RuntimeError("connection reset")
            return super().execute(sql, params)

    telemetry, ledger = KernelTelemetry(), Flaky()
    connect: Any = ledger
    start = datetime(2026, 12, 5, tzinfo=UTC)
    ledger.runs[("ITEM-9", 5)] = start
    record = telemetry._record(lambda t: None, connect)
    record(_transition(5, start))
    assert ledger.counted == {}  # not claimed: nothing dropped
    record(_transition(5, start))  # the retry
    assert ledger.counted == {"ITEM-9": 5}
    assert telemetry.transitions.value(project="proj-a", lane="walwarden") == 1


def test_a_reply_cut_short_after_a_2xx_is_unconfirmed_and_keeps_the_exporter() -> None:
    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"10\r\nshort")  # a chunk cut short: IncompleteRead
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, format: str, *args: Any) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{collector.server_address[1]}"
        tracer = Tracer("sortyard-kernel", Registry(), base)
        start = datetime(2026, 12, 5, tzinfo=UTC)
        for n in range(2):
            span = f"{n:016x}"
            tracer.span("x", trace="a" * 32, span=span, start=start, end=start, attributes={})
            tracer.flush()  # raises nothing
        assert tracer.exported.value() == 0
        assert tracer.dropped.value(why="unconfirmed") == 2
        assert tracer.dropped.value(why="export_failed") == 0
    finally:
        collector.shutdown()
        collector.server_close()


def test_a_transition_is_counted_before_its_claim_commits_and_a_failed_commit_takes_it_back() -> (
    None
):
    """The count and the span come before the claim commits (a kernel stopped first leaves it
    unclaimed for the next attempt); a commit that fails takes both back, and the retry counts
    the transition once."""
    telemetry = KernelTelemetry()

    at_commit: list[tuple[float, int]] = []

    class Committing(FakeLedger):
        fail = True

        def __enter__(self) -> FakeLedger:
            self.before = dict(self.counted)
            return self

        def __exit__(self, *exc: object) -> None:
            at_commit.append((telemetry.transitions.value(), len(telemetry.tracer.spans())))
            if self.counted != self.before and self.fail:
                self.fail = False
                self.counted = self.before  # rolled back
                raise RuntimeError("connection lost at commit")

    ledger = Committing()
    connect: Any = ledger
    start = datetime(2026, 12, 5, tzinfo=UTC)
    ledger.runs[("ITEM-9", 4)] = start
    ledger.runs[("ITEM-9", 5)] = start + timedelta(seconds=90)
    record = telemetry._record(lambda t: None, connect)
    record(_transition(5, start + timedelta(seconds=90)))
    assert at_commit[-1] == (1, 1)  # counted, its span queued, before the commit
    assert ledger.counted == {}
    assert telemetry.transitions.value() == 0  # the failed commit took it back
    assert telemetry.time_in_state.count() == 0 and telemetry.tracer.spans() == []
    record(_transition(5, start + timedelta(seconds=90)))  # the retry
    assert ledger.counted == {"ITEM-9": 5}
    assert telemetry.transitions.value(project="proj-a", lane="walwarden") == 1
    assert telemetry.time_in_state.count() == 1 and len(telemetry.tracer.spans()) == 1


def test_a_count_claimed_when_the_backlog_is_full_is_counted_with_the_labels_known() -> None:
    """A dispatch and a Job end claimed while the labelling backlog is full are counted at
    once, with the labels already kept and no database read: never dropped."""
    import queue

    telemetry, ledger = KernelTelemetry(), FakeLedger()
    connect: Any = ledger
    telemetry.where(connect, "ws", "ITEM-9")  # kept
    held = threading.Event()
    telemetry._labeller = threading.Thread(target=held.wait, daemon=True)
    telemetry._labeller.start()
    telemetry._backlog = queue.Queue(maxsize=1)
    telemetry._backlog.put_nowait(lambda *a, **k: None)  # full
    try:
        stay = {"tenant": "ws", "item": "ITEM-9", "state": "building", "_connect": connect}
        name = f"sy-{item_label('ws', 'ITEM-9')}-3"
        telemetry._claim(telemetry._stages, name, "building")
        telemetry.ended(name, JobStatus(FAILED, reason="DeadlineExceeded"), stay)
        assert (
            telemetry.job_outcomes.value(
                project="proj-a",
                lane="walwarden",
                stage="building",
                outcome="failed",
                reason="DeadlineExceeded",
            )
            == 1
        )
    finally:
        held.set()


def test_spans_an_otlp_partial_success_rejects_are_counted_dropped() -> None:
    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            body = b'{"partialSuccess":{"rejectedSpans":"1","errorMessage":"too old"}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{collector.server_address[1]}"
        tracer = Tracer("sortyard-kernel", Registry(), base)
        start = datetime(2026, 12, 5, tzinfo=UTC)
        for n in range(2):
            span = f"{n:016x}"
            tracer.span("x", trace="a" * 32, span=span, start=start, end=start, attributes={})
        tracer.flush()
        assert tracer.exported.value() == 1
        assert tracer.dropped.value(why="rejected") == 1
    finally:
        collector.shutdown()
        collector.server_close()


def test_spans_anyone_can_make_evict_only_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "OUTBOX", 4)
    monkeypatch.setattr(telemetry, "UNVETTED_OUTBOX", 2)
    tracer = Tracer("sortyard-api", Registry(), None)
    start = datetime(2026, 12, 5, tzinfo=UTC)
    for n in range(3):
        tracer.span("kept", trace="a" * 32, span=f"{n:016x}", start=start, end=start, attributes={})
    # A flood of unauthenticated refusals: each evicts only an earlier refusal.
    for n in range(100):
        tracer.span(
            "refused",
            trace="b" * 32,
            span=f"{n + 1000:016x}",
            start=start,
            end=start,
            attributes={},
            vetted=False,
        )
    spans = tracer.spans()
    assert [s["name"] for s in spans].count("kept") == 3
    assert [s["name"] for s in spans].count("refused") == 2
    assert tracer.dropped.value(why="outbox_full") == 98
    # Both shares are sent: the batch takes the kept spans first.
    sent: list[list[str]] = []
    tracer.endpoint = "http://collector/v1/traces"
    monkeypatch.setattr(tracer, "_export", lambda batch: sent.append([s["name"] for s in batch]))
    tracer.flush()
    assert sent == [["kept"] * 3 + ["refused"] * 2] and tracer.spans() == []


def test_a_malformed_endpoint_fails_its_batch_counted_and_keeps_the_exporter() -> None:
    tracer = Tracer("sortyard-kernel", Registry(), None)
    tracer.endpoint = "collector:4318/v1/traces"  # no scheme: urllib cannot build the request
    start = datetime(2026, 12, 5, tzinfo=UTC)
    for n in range(2):
        tracer.span("x", trace="a" * 32, span=f"{n:016x}", start=start, end=start, attributes={})
        tracer.flush()  # raises nothing
    assert tracer.dropped.value(why="export_failed") == 2
    assert tracer.spans() == []


def test_a_collector_trickling_its_reply_holds_the_export_no_longer_than_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sortyard import telemetry as module

    monkeypatch.setattr(module, "EXPORT_SECONDS", 1.0)
    stop = threading.Event()

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            try:
                while not stop.wait(0.2):  # a byte at a time, within the socket timeout
                    self.wfile.write(b" ")
                    self.wfile.flush()
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    try:
        tracer = Tracer("sortyard-kernel", Registry(), None)
        tracer.endpoint = f"http://127.0.0.1:{collector.server_address[1]}/v1/traces"
        start = datetime(2026, 12, 5, tzinfo=UTC)
        tracer.span("x", trace="a" * 32, span="b" * 16, start=start, end=start, attributes={})
        began = time.monotonic()
        tracer.flush()
        assert time.monotonic() - began < 5
        assert tracer.dropped.value(why="unconfirmed") == 1
        assert tracer.exported.value() == 0
    finally:
        stop.set()
        collector.shutdown()
        collector.server_close()


def test_close_sends_the_spans_still_buffered() -> None:
    got: list[int] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append(len(body["resourceSpans"][0]["scopeSpans"][0]["spans"]))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    try:
        tracer = Tracer("sortyard-kernel", Registry(), None)
        tracer.endpoint = f"http://127.0.0.1:{collector.server_address[1]}/v1/traces"
        start = datetime(2026, 12, 5, tzinfo=UTC)
        tracer.span("x", trace="a" * 32, span="b" * 16, start=start, end=start, attributes={})
        tracer.close(5)
        assert got == [1] and tracer.exported.value() == 1
    finally:
        collector.shutdown()
        collector.server_close()


def test_a_transition_whose_count_failed_is_counted_before_the_next_of_its_item() -> None:
    """A transient database error after the ledger write: the transition is owed, and counted
    (first, in order) when the next transition of the item is recorded; neither is lost."""
    down = [True]

    class Flaky(FakeLedger):
        def execute(self, sql: str, params: Any = ()) -> _Row:
            if down[0]:
                raise OSError("connection reset")
            return super().execute(sql, params)

    telemetry, ledger = KernelTelemetry(), Flaky()
    connect: Any = ledger
    start = datetime(2026, 12, 5, tzinfo=UTC)
    ledger.runs[("ITEM-9", 5)] = start
    ledger.runs[("ITEM-9", 6)] = start + timedelta(seconds=30)
    record = telemetry._record(lambda t: None, connect)
    record(_transition(5, start))
    assert telemetry.transitions.value(project="proj-a", lane="walwarden") == 0
    down[0] = False
    record(_transition(6, start + timedelta(seconds=30)))
    assert ledger.counted == {"ITEM-9": 6}
    assert telemetry.transitions.value(project="proj-a", lane="walwarden") == 2


def test_a_transition_whose_count_failed_is_retried_though_no_other_comes() -> None:
    down = [True]

    class Flaky(FakeLedger):
        def execute(self, sql: str, params: Any = ()) -> _Row:
            if down[0]:
                raise OSError("connection reset")
            return super().execute(sql, params)

    telemetry, ledger = KernelTelemetry(), Flaky()
    connect: Any = ledger
    start = datetime(2026, 12, 5, tzinfo=UTC)
    ledger.runs[("ITEM-9", 5)] = start
    telemetry._record(lambda t: None, connect)(_transition(5, start))
    down[0] = False
    telemetry.retry_owed()  # what the sweep timer does
    assert ledger.counted == {"ITEM-9": 5}
    assert telemetry.transitions.value(project="proj-a", lane="walwarden") == 1


def test_a_transition_whose_count_failed_is_counted_by_a_restarted_kernel() -> None:
    """The owed list is the ledger's: a kernel that stopped before retrying a failed count
    leaves the transition unclaimed, and the next kernel's sweep counts it, in order."""
    down = [True]

    class Flaky(FakeLedger):
        def execute(self, sql: str, params: Any = ()) -> _Row:
            if down[0]:
                raise OSError("connection reset")
            return super().execute(sql, params)

    ledger = Flaky()
    connect: Any = ledger
    start = datetime(2026, 12, 5, tzinfo=UTC)
    ledger.runs[("ITEM-9", 5)] = start
    ledger.runs[("ITEM-9", 6)] = start + timedelta(seconds=30)
    KernelTelemetry()._record(lambda t: None, connect)(_transition(5, start))
    assert ledger.counted == {}
    down[0] = False
    restarted = KernelTelemetry()  # the first kernel's owed list is gone with it
    restarted._ledger = connect
    restarted.retry_owed()  # what its sweep timer does
    assert ledger.counted == {"ITEM-9": 6}
    assert restarted.transitions.value(project="proj-a", lane="walwarden") == 2


def test_a_job_a_cleanup_deletes_is_owed_so_a_kernel_stopped_first_loses_no_count() -> None:
    """The cleanup lists a Job failed and deletes it; the kernel stops before its labelling
    thread counts it. Its outcome was written owed before the Job's delete: the next kernel's
    sweep counts it, with its labels and reason, once."""
    ledger = FakeLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    ledger.stages[3] = "building"
    stopped = KernelTelemetry()
    stopped._later = lambda work: None  # type: ignore[method-assign]  # stops before labelling
    jobs = FakeJobs()
    jobs.jobs[name] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    counted = stopped.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    stopped._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert not jobs.jobs and name in jobs.secrets_deleted
    assert stopped.job_outcomes.value(outcome="failed") == 0

    restarted = KernelTelemetry()
    restarted.recount_jobs(connect)
    restarted.recount_jobs(connect)
    assert (
        restarted.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="BackoffLimitExceeded"
        )
        == 1
    )
    assert not ledger.jobs_owed


def test_a_cleanup_whose_owed_writer_gets_no_thread_still_owes_before_deleting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The delete threads took the last thread slots: the owed writer's thread is refused, and
    is started again once the Secret deletes are tried, still before the ended Job is deleted,
    so a kernel stopped before counting it loses no count."""
    ledger = FakeLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    ledger.stages[3] = "building"
    stopped = KernelTelemetry()
    stopped._later = lambda work: None  # type: ignore[method-assign]  # stops before labelling
    owed_at_delete: list[bool] = []

    class Watching(FakeJobs):
        def delete_job(self, job: str) -> None:
            owed_at_delete.append(any(key[1] == job for key in ledger.jobs_owed))
            super().delete_job(job)

    jobs = Watching()
    jobs.jobs[name] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    real_start = threading.Thread.start
    refused: list[str] = []

    def start(thread: threading.Thread) -> None:
        if thread.name == "job-owe" and not refused:
            refused.append(thread.name)
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    counted = stopped.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    stopped._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert refused
    assert owed_at_delete == [True]
    assert not jobs.jobs

    restarted = KernelTelemetry()
    restarted.recount_jobs(connect)
    assert (
        restarted.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="BackoffLimitExceeded"
        )
        == 1
    )


@pytest.mark.parametrize("error", [RuntimeError, MemoryError])
def test_a_cleanup_whose_owed_writer_never_gets_a_thread_writes_nothing_inline(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    """The owed writer's thread is refused every time (whatever the error): the cleanup never
    writes the owed rows on its own thread (a database that does not answer would hold its
    deletes past the bounded wait), gives the writer's permit back, and counts the Job here;
    and it keeps the ended Job (its Secret revoked) and fails, so its retry writes the outcome
    owed before deleting it, never leaving it only in this process."""
    ledger = FakeLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    ledger.stages[3] = "building"
    telemetry = KernelTelemetry()
    jobs = FakeJobs()
    jobs.jobs[name] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    real_start = threading.Thread.start
    refused: list[str] = []

    def start(thread: threading.Thread) -> None:
        if thread.name == "job-owe":
            refused.append(thread.name)
            raise error("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    jobs.secrets.add(name)
    with pytest.raises(RuntimeError, match="owed outcomes"):
        telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(
            stay
        )
    assert len(refused) == 2
    assert not ledger.jobs_owed
    assert name in jobs.jobs  # kept: no owed row was even attempted
    assert name not in jobs.secrets  # its Secret revoked all the same
    for _ in range(_OWE_WRITERS):
        assert telemetry._writers.acquire(False)  # every permit given back
    assert telemetry.settled(5)
    assert (
        telemetry.job_outcomes.value(
            **WHERE, stage="building", outcome="failed", reason="BackoffLimitExceeded"
        )
        == 1
    )


def test_a_refused_owed_writer_settles_no_deferred_claim_on_the_cleanups_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poll deferred its claim to the cleanup's owed write, and no thread is to be had for
    the writer nor for a reclaim: settling the refused write makes no ledger call on the
    cleanup's thread; the deferred claim waits for a reclaiming thread instead, which the
    sweep timer's retry starts once threads are to be had."""
    ledger = FakeLedger()
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    ledger.stages[3] = "building"
    cleanup_threads: list[int] = []
    on_cleanup: list[str] = []

    reclaimed: list[str] = []

    def connect() -> Any:
        if threading.get_ident() in cleanup_threads:
            on_cleanup.append(name)
        if threading.current_thread().name == "job-reclaim":
            reclaimed.append(name)
        return ledger()

    telemetry = KernelTelemetry()
    jobs = FakeJobs()
    jobs.jobs[name] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    real_start = threading.Thread.start

    def start(thread: threading.Thread) -> None:
        if thread.name in ("job-owe", "job-reclaim"):
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    begin = telemetry.owe_begin
    labels = {**WHERE, "stage": "building", "outcome": "failed", "reason": "x"}
    polled = {"tenant": "ws-a", "item": "ITEM-9", "_connect": connect}

    def begin_deferring(listed: Any) -> Any:
        finish = begin(listed)
        telemetry._owings[name].then(
            lambda w: telemetry._owing_ended(name, labels, w, polled)  # a poll's deferral
        )
        return finish

    telemetry.owe_begin = begin_deferring  # type: ignore[method-assign, assignment]
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}

    def cleanup(s: Any) -> None:
        cleanup_threads.append(threading.get_ident())
        counted.delete_earlier(label, 5)

    with pytest.raises(RuntimeError, match="owed outcomes"):
        telemetry._owner("worker-launcher", cleanup, connect)(stay)
    assert not on_cleanup
    assert [n for n, _, _ in telemetry._reclaims] == [name]  # waiting, never counted unclaimed
    # The sweep timer's retry, threads still refused: no claim on the sweep's own thread (a
    # stalled ledger call would hold every later sweep); the Job still waits.
    cleanup_threads.append(threading.get_ident())  # the sweep's thread: no claim made here
    telemetry.retry_owed()
    assert not on_cleanup
    assert [n for n, _, _ in telemetry._reclaims] == [name]
    assert telemetry._reclaiming == 0 and telemetry._reclaim_threads == 0
    assert not reclaimed
    # Threads to be had again: the sweep timer's retry starts the reclaim nothing else would.
    monkeypatch.setattr(threading.Thread, "start", real_start)
    telemetry.retry_owed()  # what the sweep timer does
    assert telemetry.reclaimed(5)
    assert not telemetry._reclaims
    assert reclaimed == [name]  # asked of the ledger on a reclaiming thread of its own


def test_a_job_a_cleanup_owes_and_counts_is_not_counted_again_by_the_sweep() -> None:
    ledger = FakeLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[f"sy-{label}-3"] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert telemetry.settled(5)
    telemetry.recount_jobs(connect)
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1
    assert not ledger.jobs_owed


class _SlowLedger(FakeLedger):
    """A ledger whose owed-row write stalls until released."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def execute(self, sql: str, params: Any = ()) -> _Row:
        if "job_counted" in sql and "counted)" in sql:
            self.release.wait(10)
        return super().execute(sql, params)


def test_a_stalled_owed_write_holds_no_running_job_and_no_secret_and_ends_in_bounded_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleanup lists one Job ended and one running; the ledger stalls on the owed write.
    Every Secret and the running Job are deleted before telemetry writes anything, and the
    ended Job's delete waits `OWE_SECONDS` at most; it is still counted, once."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "OWE_SECONDS", 0.2)
    ledger = _SlowLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    ended, running = f"sy-{label}-2", f"sy-{label}-3"
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[ended] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    jobs.jobs[running] = JobStatus(RUNNING)
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    order: list[str] = []
    real_delete_job = jobs.delete_job

    def delete_job(name: str) -> None:
        order.append(name)
        real_delete_job(name)

    jobs.delete_job = delete_job  # type: ignore[method-assign]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    started = time.monotonic()
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert time.monotonic() - started < 5
    assert order == [running, ended] and not jobs.jobs
    assert set(jobs.secrets_deleted) == {ended, running}
    ledger.release.set()
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed", reason="BackoffLimitExceeded") == 1


def test_an_old_owed_job_is_not_pruned_by_another_jobs_claim() -> None:
    from sortyard.services.kernel_telemetry import _JOB_CLAIM

    pruned = _JOB_CLAIM.split(" INSERT ")[0]
    assert "WHERE counted AND counted_at" in pruned


@requires_postgres
def test_a_job_claim_outlives_the_jobs_configured_retention() -> None:
    """A counted Job's claim is kept past the worker Job's retention (however long it is
    configured), so a Job the cluster still holds is never counted again; claims past it are
    pruned by the next claim, and an owed row by nothing."""
    from sortyard.services.kernel_telemetry import _JOB_CLAIM, claim_seconds
    from tests.pg import migrated_database

    assert claim_seconds(600) == 30 * 86400
    ttl = 60 * 86400  # Jobs kept 60 days after they end
    keep = claim_seconds(ttl)
    assert keep > ttl
    telemetry = KernelTelemetry()
    telemetry.keep_jobs(ttl)
    assert telemetry.claim_seconds == keep
    for made in migrated_database():
        conninfo = psycopg.conninfo.make_conninfo(dbname=made.name)
        with psycopg.connect(conninfo, autocommit=True) as conn:
            for name, age_days, counted in (
                ("sy-a-1", 45, True),  # ended 45 days ago: its Job is still held
                ("sy-a-2", keep // 86400 + 1, True),  # past any Job's life
                ("sy-a-3", keep // 86400 + 1, False),  # owed: never pruned
            ):
                conn.execute(
                    "INSERT INTO sortyard.job_counted (workspace_id, job_name, counted,"
                    " counted_at) VALUES ('ws-a', %s, %s, now() - make_interval(days => %s))",
                    (name, counted, age_days),
                )
            assert conn.execute(_JOB_CLAIM, (keep, "ws-a", "sy-a-9", "ws-a", "sy-a-9")).fetchone()
            # The Job held 45 days on is seen again: its claim is still there, so no count.
            again = conn.execute(_JOB_CLAIM, (keep, "ws-a", "sy-a-1", "ws-a", "sy-a-1"))
            assert again.fetchone() is None
            left = {r[0] for r in conn.execute("SELECT job_name FROM sortyard.job_counted")}
            assert left == {"sy-a-1", "sy-a-3", "sy-a-9"}


def test_open_jobs_past_the_cache_bound_are_all_kept_for_the_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_REMEMBERED", 3)
    telemetry = KernelTelemetry()
    telemetry._tick_beside = lambda: None  # type: ignore[method-assign]
    telemetry._later = lambda work: None  # type: ignore[method-assign]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "_connect": FakeLedger()}
    token = kernel_telemetry._STAY.set(stay)
    try:
        for n in range(5):
            telemetry.launched(f"sy-{item_label('ws-a', 'ITEM-9')}-{n}")
        for n in range(5, 8):
            telemetry.seen_running(f"sy-{item_label('ws-a', 'ITEM-9')}-{n}")
    finally:
        kernel_telemetry._STAY.reset(token)
    assert len(telemetry._open) == 8


def test_a_project_no_record_of_the_workspace_has_is_no_kernel_label() -> None:
    class Unregistered(FakeLedger):
        def execute(self, sql: str, params: Any = ()) -> _Row:
            if "item_spec" in sql:
                assert "sortyard.project AS p" in sql
                return _Row((None, "walwarden"))
            return super().execute(sql, params)

    where = KernelTelemetry().where(Unregistered(), "ws-a", "ITEM-9")  # type: ignore[arg-type]
    assert (where.project, where.lane) == ("unknown", "walwarden")


@pytest.mark.parametrize("rejected", ["1e999", '"x"', "-3", "[1]", "1.5", "true", '"-1"'])
def test_a_malformed_rejection_count_is_none(rejected: str) -> None:
    body = b'{"partialSuccess": {"rejectedSpans": ' + rejected.encode() + b"}}"
    assert telemetry._rejected(body) is None
    assert telemetry._rejected(b"") == 0
    assert telemetry._rejected(b'{"partialSuccess": {"rejectedSpans": "2"}}') == 2


def test_a_malformed_rejection_count_leaves_the_batch_unconfirmed() -> None:
    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            body = b'{"partialSuccess":{"rejectedSpans":"lots","errorMessage":"no"}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    try:
        tracer = Tracer(
            "sortyard-kernel", Registry(), f"http://127.0.0.1:{collector.server_address[1]}"
        )
        start = datetime(2026, 12, 5, tzinfo=UTC)
        for n in range(2):
            tracer.span(
                "x", trace="a" * 32, span=f"{n:016x}", start=start, end=start, attributes={}
            )
        tracer.flush()
        assert tracer.exported.value() == 0
        assert tracer.dropped.value(why="unconfirmed") == 2
    finally:
        collector.shutdown()


@pytest.mark.parametrize(
    "body",
    [
        b"<html>502 Bad Gateway</html>",  # an error page a gateway answers 200 with
        b"[" * 100_000,  # nested past the parser's depth
        b"[]",
        b'"ok"',
        b'{"partialSuccess": "none"}',
        b'{"partialSuccess": [1]}',
    ],
)
def test_a_reply_that_is_no_acknowledgement_is_unconfirmed(body: bytes) -> None:
    assert telemetry._rejected(body) is None


def test_an_acknowledgement_without_a_rejection_confirms_the_batch() -> None:
    assert telemetry._rejected(b"{}") == 0
    assert telemetry._rejected(b" \n") == 0
    assert telemetry._rejected(b'{"partialSuccess": null}') == 0
    assert telemetry._rejected(b'{"partialSuccess": {}}') == 0


def test_a_collector_message_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            body = b'{"partialSuccess":{"rejectedSpans":1,"errorMessage":"Bearer s3cret"}}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    try:
        tracer = Tracer(
            "sortyard-kernel", Registry(), f"http://127.0.0.1:{collector.server_address[1]}"
        )
        start = datetime(2026, 12, 5, tzinfo=UTC)
        tracer.span("x", trace="a" * 32, span="0" * 16, start=start, end=start, attributes={})
        with caplog.at_level(logging.DEBUG):
            tracer.flush()
        assert tracer.dropped.value(why="rejected") == 1
        assert "s3cret" not in caplog.text
    finally:
        collector.shutdown()


def test_an_endpoint_is_logged_without_its_credentials() -> None:
    shown = telemetry._shown("https://user:pw@collector.example:4318/v1/traces?token=s3cret")
    assert shown == "https://collector.example:4318"
    assert "s3cret" not in shown and "pw" not in shown
    shown = telemetry._shown("https://collector.example/t/s3cret/v1/traces")
    assert shown == "https://collector.example"


def test_a_transition_recounted_from_the_ledger_keeps_its_outcome_and_default() -> None:
    """A restarted kernel counts a transition the one before it never did: its span carries
    the outcome and default the ledger's Event holds, as a live span does."""
    ledger = FakeLedger()
    connect: Any = ledger
    start = datetime(2026, 12, 5, tzinfo=UTC)
    ledger.runs[("ITEM-9", 4)] = start
    ledger.runs[("ITEM-9", 5)] = start + timedelta(seconds=30)
    ledger.held[("ITEM-9", 5)] = ("fixing", "building", "default")
    ledger.facts[("ITEM-9", 5)] = ("stuck", "fix it")
    ledger.counted["ITEM-9"] = 4
    restarted = KernelTelemetry()
    restarted.recount_ledger(connect)
    (span,) = restarted.tracer.spans()
    attributes = {a["key"]: a["value"] for a in span["attributes"]}
    assert attributes["sortyard.outcome"] == {"stringValue": "stuck"}
    assert attributes["sortyard.default"] == {"stringValue": "fix it"}


def test_a_failed_stage_read_labels_a_job_unknown_never_the_cleanups_state() -> None:
    class NoStage(FakeLedger):
        def execute(self, sql: str, params: Any = ()) -> _Row:
            if "dispatch = %s" in sql:
                raise OSError("connection reset")
            return super().execute(sql, params)

    ledger = NoStage()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[f"sy-{label}-3"] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(stage="fixing") == 0
    assert telemetry.job_outcomes.value(stage="unknown", reason="DeadlineExceeded") == 1


def test_stalled_owed_writers_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every cleanup with an ended Job finds the owed write stalled: no more than
    `_OWE_WRITERS` writer threads are ever alive, and each cleanup still ends promptly."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "OWE_SECONDS", 0.05)
    ledger = _SlowLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 50}
    try:
        for n in range(10):
            jobs.jobs[f"sy-{label}-{n}"] = JobStatus(FAILED, reason="BackoffLimitExceeded")
            telemetry._owner("w", lambda s: counted.delete_earlier(label, 50), connect)(stay)
            writers = [t for t in threading.enumerate() if t.name == "job-owe"]
            assert len(writers) <= kernel_telemetry._OWE_WRITERS
    finally:
        ledger.release.set()
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed") == 10


def test_a_stalled_ledger_recovery_holds_no_job_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "SWEEP_SECONDS", 0.05)
    telemetry = KernelTelemetry()
    stalled, swept = threading.Event(), threading.Event()
    telemetry.retry_owed = lambda: stalled.wait(10)  # type: ignore[method-assign,assignment]
    telemetry.sweep = lambda force=False: swept.set()  # type: ignore[method-assign]
    try:
        telemetry._tick_beside()
        assert swept.wait(5)
    finally:
        stalled.set()


class _ClaimlessLedger(FakeLedger):
    """A ledger whose Job claims fail (a write outage): its owed rows stay owed."""

    outage = True

    def execute(self, sql: str, params: Any = ()) -> _Row:
        if self.outage and "job_counted" in sql and "RETURNING" in sql:
            raise OSError("write outage")
        return super().execute(sql, params)


def test_an_owed_job_whose_claim_fails_is_counted_once_when_a_claim_succeeds() -> None:
    """Each sweep during a write outage counts nothing of a Job owed in the ledger (its row
    stays owed); the first sweep whose claim commits counts it, once."""
    ledger = _ClaimlessLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    ledger.stages[3] = "building"
    ledger.jobs_owed[("ws-a", name)] = ("ws-a", name, "ITEM-9", "fixing", FAILED, "Deadline")
    telemetry = KernelTelemetry()
    for _ in range(3):
        telemetry.recount_jobs(connect)
    assert telemetry.job_outcomes.value(outcome="failed") == 0
    assert ledger.jobs_owed
    ledger.outage = False  # the outage ends
    telemetry.recount_jobs(connect)
    telemetry.recount_jobs(connect)
    assert telemetry.job_outcomes.value(**WHERE, stage="building", outcome="failed") == 1
    assert not ledger.jobs_owed


def test_a_job_a_cleanup_owes_whose_claim_fails_is_left_to_the_sweep() -> None:
    ledger = _ClaimlessLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[f"sy-{label}-3"] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert telemetry.settled(5)
    telemetry.recount_jobs(connect)
    assert telemetry.job_outcomes.value(outcome="failed") == 0
    ledger.outage = False  # the outage ends
    telemetry.recount_jobs(connect)
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1


def test_a_withdrawn_span_puts_back_the_span_it_evicted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "OUTBOX", 2)
    tracer = Tracer("sortyard-kernel", Registry(), None)
    start = datetime(2026, 12, 5, tzinfo=UTC)
    for n in range(2):
        tracer.span("kept", trace="a" * 32, span=f"{n:016x}", start=start, end=start, attributes={})
    evicted = tracer.span(
        "rolled back", trace="a" * 32, span="f" * 16, start=start, end=start, attributes={}
    )
    assert evicted is not None and evicted["spanId"] == "0" * 16
    tracer.withdraw("a" * 32, "f" * 16, evicted)
    assert [s["spanId"] for s in tracer.spans()] == [f"{n:016x}" for n in range(2)]
    assert tracer.dropped.value(why="outbox_full") == 0


def test_a_cleanup_whose_job_delete_fails_still_deletes_every_secret() -> None:
    """A running Job's delete that fails (its ConfigMap's, say) holds no later Secret's delete,
    nor its own Secret's delete after it (a launch retry may have put it back): every Secret
    is deleted, and the cleanup still fails."""
    label = item_label("ws-a", "ITEM-9")
    names = [f"sy-{label}-{n}" for n in (1, 2, 3)]

    class Refusing(FakeJobs):
        def delete_job(self, name: str) -> None:
            if name == names[0]:
                self.secrets.add(name)  # put back by a launch retry before the Job's delete
                raise JobsError("DELETE configmaps answered 503")
            super().delete_job(name)

    telemetry, jobs = KernelTelemetry(), Refusing()
    for name in names:
        jobs.jobs[name] = JobStatus(RUNNING)
    jobs.jobs[names[2]] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    with pytest.raises(JobsError):
        counted.delete_earlier(label, 5)
    assert sorted(set(jobs.secrets_deleted)) == sorted(names)
    assert jobs.secrets_deleted.count(names[0]) == 2  # again after its failed Job delete
    assert not jobs.secrets
    assert list(jobs.jobs) == [names[0]]


def test_a_cleanup_whose_secret_delete_fails_still_counts_a_job_listed_ended() -> None:
    """A Job the listing shows ended whose Secret's delete fails is left for the retry, but
    its outcome is counted now: the cluster may expire it before the retry lists it again."""
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"

    class Refusing(FakeJobs):
        def delete_secret(self, name: str) -> None:
            raise JobsError("DELETE secrets answered 503")

    telemetry, jobs = KernelTelemetry(), Refusing()
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    with pytest.raises(JobsError):
        counted.delete_earlier(label, 5)
    assert telemetry.settled(5)
    assert list(jobs.jobs) == [name]  # not deleted: its Secret still stands
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1
    jobs.jobs.pop(name)  # expired before the retry; the retry counts nothing again
    counted.delete_earlier(label, 5)
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed") == 1


class _SlowClaimlessLedger(_SlowLedger):
    """A ledger whose owed-row write stalls until released and whose Job claims fail."""

    outage = True

    def execute(self, sql: str, params: Any = ()) -> _Row:
        if self.outage and "job_counted" in sql and "RETURNING" in sql:
            raise OSError("write outage")
        return super().execute(sql, params)


def _owe_writers_done(timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(t.name == "job-owe" for t in threading.enumerate()):
            return True
        time.sleep(0.01)
    return False


def test_a_late_owed_write_whose_claim_failed_is_counted_once_in_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cleanup stops waiting for its owed write; the Job's claim then fails (an outage);
    the write commits late. The Job is owed in the ledger, so this kernel does not count it
    as well: the sweep after the outage counts it, once in all."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "OWE_SECONDS", 0.05)
    ledger = _SlowClaimlessLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[f"sy-{label}-3"] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed") == 0
    ledger.release.set()  # the owed write commits late
    assert _owe_writers_done()
    assert telemetry.job_outcomes.value(outcome="failed") == 0
    assert ledger.jobs_owed
    ledger.outage = False  # the outage ends
    restarted = KernelTelemetry()
    restarted.recount_jobs(connect)
    total = telemetry.job_outcomes.value(outcome="failed")
    assert total + restarted.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1


def test_a_late_owed_write_that_fails_leaves_the_job_counted_here() -> None:
    """The owed write never commits and the claim fails: this kernel counts the Job, once."""
    from sortyard.services import kernel_telemetry

    owing = kernel_telemetry._Owing()
    telemetry = KernelTelemetry()
    labels = {"project": "p", "lane": "l", "stage": "s", "outcome": "failed", "reason": "r"}
    owing.then(lambda w: telemetry._settle_unclaimed(labels, w, False))
    assert telemetry.job_outcomes.value(outcome="failed") == 0
    owing.settle(False)
    assert telemetry.job_outcomes.value(outcome="failed") == 1


def test_a_job_read_ended_whose_pods_are_unread_is_counted_though_it_is_gone_next() -> None:
    """The Job's own conditions say it failed, its pods' read fails, and it is gone before
    any read again: its outcome, from those conditions, is still counted."""
    from sortyard.lane.jobs import PodsUnread

    telemetry, ledger = KernelTelemetry(), FakeLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"

    class Vanishing(FakeJobs):
        def status(self, name: str) -> JobStatus | None:
            self.jobs.pop(name, None)  # gone by the next read
            raise PodsUnread("GET pods answered 503", JobStatus(FAILED, reason="BackoffLimit"))

        def get(self, name: str) -> dict[str, Any] | None:
            return None

    jobs = Vanishing()
    jobs.jobs[name] = JobStatus(FAILED, reason="BackoffLimit")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 3}
    verdicts: list[str] = []
    telemetry._owner("w", lambda s: verdicts.append(counted.settle(name)), connect)(stay)  # type: ignore[attr-defined]
    assert verdicts == ["ended"]
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed", reason="BackoffLimit") == 1


def test_a_job_counted_after_its_poll_claim_failed_is_not_owed_by_a_later_cleanup() -> None:
    """The poll sees the Job fail, its claim fails (an outage), and it is counted here. A
    cleanup then lists it ended and writes its row: counted, never owed, so the sweep (of this
    kernel or one restarted) counts it no more."""
    ledger = _ClaimlessLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 3}
    telemetry._owner("w", lambda s: counted.settle(name), connect)(stay)  # type: ignore[attr-defined]
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1
    later = {**stay, "dispatch": 5}
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(later)
    assert telemetry.settled(5)
    assert not jobs.jobs and not ledger.jobs_owed
    ledger.outage = False  # the outage ends
    telemetry.recount_jobs(connect)
    restarted = KernelTelemetry()
    restarted.recount_jobs(connect)
    assert telemetry.job_outcomes.value(outcome="failed") == 1
    assert restarted.job_outcomes.value(outcome="failed") == 0


class _StalledConnectLedger(_SlowClaimlessLedger):
    """Its owed-row write's connection stalls until released; that write is a transaction,
    committed only when its block ends without error. Its Job claims fail."""

    def __init__(self) -> None:
        super().__init__()
        self._pending = threading.local()

    def __enter__(self) -> FakeLedger:
        if threading.current_thread().name == "job-owe":
            self.release.wait(10)
            self._pending.rows = []
        return self

    def __exit__(self, *exc: object) -> None:
        rows = getattr(self._pending, "rows", None)
        self._pending.rows = None
        if rows is not None and exc[0] is None:
            for sql, params in rows:
                FakeLedger.execute(self, sql, params)

    def execute(self, sql: str, params: Any = ()) -> _Row:
        rows = getattr(self._pending, "rows", None)
        if rows is not None and "job_counted" in sql and "counted)" in sql:
            rows.append((sql, params))
            return _Row(None)
        return super().execute(sql, params)


def test_a_count_deferred_to_a_stalled_owed_write_is_made_by_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cleanup's owed write stalls on its connection; the Job's claim fails, so its count
    waits on that write. By the write's deadline the Job is counted here, and the write, once
    it resumes, rolls back: no owed row is left for a sweep to count again."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "OWE_SECONDS", 0.05)
    monkeypatch.setattr(kernel_telemetry, "OWE_DEADLINE_SECONDS", 0.3)
    ledger = _StalledConnectLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[f"sy-{label}-3"] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert telemetry.settled(5)
    deadline = time.monotonic() + 5
    while telemetry.job_outcomes.value(outcome="failed") == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1
    ledger.release.set()  # the stalled write resumes, past its deadline
    assert _owe_writers_done()
    assert not ledger.jobs_owed
    ledger.outage = False
    restarted = KernelTelemetry()
    restarted.recount_jobs(connect)
    assert restarted.job_outcomes.value(outcome="failed") == 0
    assert telemetry.job_outcomes.value(outcome="failed") == 1


def test_a_count_deferred_to_a_stalled_owed_write_is_not_made_when_another_kernel_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cleanup's owed write stalls; the Job's claim fails, so its count waits on that
    write. Another kernel claims and counts the Job meanwhile: by the write's deadline the
    ledger is asked again, and the Job is not counted here as well."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "OWE_SECONDS", 0.05)
    monkeypatch.setattr(kernel_telemetry, "OWE_DEADLINE_SECONDS", 0.5)
    ledger = _StalledConnectLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert telemetry.settled(5)
    ledger.outage = False  # the outage ends; another kernel claims the Job and counts it
    other = kernel_telemetry._JOB_CLAIM
    assert ledger.execute(other, (86400, "ws-a", name, "ws-a", name)).fetchone() is not None
    time.sleep(0.8)  # past the write's deadline
    assert telemetry.settled(5)
    assert telemetry.job_outcomes.value(outcome="failed") == 0
    ledger.release.set()
    assert _owe_writers_done()
    assert not ledger.jobs_owed


def test_a_settled_owed_write_leaves_no_deadline_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """A count deferred to an owed write bounds it by a deadline; the write settling first
    ends that deadline's thread at once, so settled writes leave no threads behind."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "OWE_DEADLINE_SECONDS", 60.0)
    owings = [kernel_telemetry._Owing() for _ in range(20)]
    for owing in owings:
        owing.then(lambda w: None)
        owing.bound()
    assert any(t.name == "job-owe-deadline" for t in threading.enumerate())
    for owing in owings:
        owing.settle(True)
    deadline = time.monotonic() + 5
    while any(t.name == "job-owe-deadline" for t in threading.enumerate()):
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_a_deferred_count_whose_owed_write_failed_is_made_while_the_labeller_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cleanup's owed write stalls past its deadline, so the Job is claimed again. A label
    read stalled on the labelling thread does not hold that claim: the Job is counted (claimed
    in the ledger) by the deadline, and no sweep counts it again."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "OWE_SECONDS", 0.05)
    monkeypatch.setattr(kernel_telemetry, "OWE_DEADLINE_SECONDS", 0.5)
    ledger = _StalledConnectLedger()
    connect: Any = ledger
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"
    telemetry, jobs = KernelTelemetry(), FakeJobs()
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    stay = {"tenant": "ws-a", "item": "ITEM-9", "state": "fixing", "dispatch": 5}
    telemetry._owner("worker-launcher", lambda s: counted.delete_earlier(label, 5), connect)(stay)
    assert telemetry.settled(5)
    stalled = threading.Event()

    def stall(read: bool = True) -> None:  # a label read that stalls
        stalled.wait(10)

    telemetry._later(stall)
    ledger.outage = False  # claims succeed again
    try:
        deadline = time.monotonic() + 5
        while telemetry.job_outcomes.value(outcome="failed") == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 1
    finally:
        stalled.set()
        ledger.release.set()
    assert telemetry.settled(5)
    assert _owe_writers_done()
    assert not ledger.jobs_owed
    restarted = KernelTelemetry()
    restarted.recount_jobs(connect)
    assert restarted.job_outcomes.value(outcome="failed") == 0
    assert telemetry.job_outcomes.value(outcome="failed") == 1


class _GatedClaims:
    """A ledger whose Job claims each succeed once its gate (by Job name) opens."""

    def __init__(self) -> None:
        self.gates: dict[str, threading.Event] = {}
        self.claimed: list[str] = []

    def __call__(self) -> Any:
        ledger = self

        class Conn:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, *exc: Any) -> None:
                return None

            def execute(self, sql: str, params: Any = ()) -> Any:
                if params and len(params) == 5:
                    name = str(params[2])
                    ledger.gates.setdefault(name, threading.Event()).wait(10)
                    ledger.claimed.append(name)

                class Rows:
                    def fetchone(self) -> Any:
                        return (1,)

                return Rows()

        return Conn()


def _reclaim_labels(reason: str) -> dict[str, str]:
    return {"project": "p", "lane": "l", "stage": "s", "outcome": "failed", "reason": reason}


def test_a_reclaim_finding_every_thread_busy_waits_for_the_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With every reclaiming thread held by a slow claim, a further Job whose owed write did
    not commit is not counted at once (unclaimed, another kernel may count it): it waits its
    turn and is counted once, by its claim."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_RECLAIMERS", 1)
    ledger, telemetry = _GatedClaims(), KernelTelemetry()
    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": ledger}
    ledger.gates["sy-a-1"] = threading.Event()
    telemetry._owing_ended("sy-a-1", _reclaim_labels("One"), False, stay)
    telemetry._owing_ended("sy-a-2", _reclaim_labels("Two"), False, stay)
    time.sleep(0.2)
    assert telemetry.job_outcomes.value(outcome="failed", reason="Two") == 0
    ledger.gates["sy-a-1"].set()
    ledger.gates.setdefault("sy-a-2", threading.Event()).set()
    assert telemetry.reclaimed(5)
    assert ledger.claimed == ["sy-a-1", "sy-a-2"]
    assert telemetry.job_outcomes.value(outcome="failed", reason="One") == 1
    assert telemetry.job_outcomes.value(outcome="failed", reason="Two") == 1


def test_drain_waits_for_jobs_being_claimed_again() -> None:
    """A Job being claimed again at shutdown is counted before drain returns."""
    ledger, telemetry = _GatedClaims(), KernelTelemetry()
    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": ledger}
    gate = ledger.gates["sy-b-1"] = threading.Event()
    telemetry._owing_ended("sy-b-1", _reclaim_labels("Late"), False, stay)
    threading.Timer(0.2, gate.set).start()
    telemetry.drain(5)
    assert telemetry.job_outcomes.value(outcome="failed", reason="Late") == 1


def test_a_reclaim_stalled_past_its_deadline_gives_its_thread_to_the_jobs_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reclaiming thread stalled in the ledger past its claim's deadline (the Job counted
    here) no longer holds the Jobs waiting behind it: another thread claims them, and drain
    does not wait for the stalled call."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_RECLAIMERS", 1)
    monkeypatch.setattr(kernel_telemetry, "OWE_DEADLINE_SECONDS", 0.3)
    ledger, telemetry = _GatedClaims(), KernelTelemetry()
    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": ledger}
    stalled = ledger.gates["sy-c-1"] = threading.Event()
    ledger.gates["sy-c-2"] = threading.Event()
    ledger.gates["sy-c-2"].set()
    try:
        telemetry._owing_ended("sy-c-1", _reclaim_labels("Stalled"), False, stay)
        telemetry._owing_ended("sy-c-2", _reclaim_labels("Queued"), False, stay)
        assert telemetry.reclaimed(5)
        assert ledger.claimed == ["sy-c-2"]
        assert telemetry.job_outcomes.value(outcome="failed", reason="Queued") == 1
        assert telemetry.job_outcomes.value(outcome="failed", reason="Stalled") == 1
    finally:
        stalled.set()
    time.sleep(0.2)  # the stalled claim, resumed past its deadline, rolls back uncounted
    assert telemetry.job_outcomes.value(outcome="failed", reason="Stalled") == 1


def test_jobs_waiting_on_a_ledger_every_reclaim_thread_is_stalled_in_wait_for_its_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With as many reclaiming threads alive as allowed, every one stalled past its deadline,
    a Job waiting is not counted unclaimed (another kernel may have claimed it): it waits,
    and the stalled thread, once its call returns, gives its place to a claim of it."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_RECLAIMERS", 1)
    monkeypatch.setattr(kernel_telemetry, "_RECLAIM_THREADS", 1)
    monkeypatch.setattr(kernel_telemetry, "OWE_DEADLINE_SECONDS", 0.3)
    ledger, telemetry = _GatedClaims(), KernelTelemetry()
    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": ledger}
    stalled = ledger.gates["sy-d-1"] = threading.Event()
    ledger.gates["sy-d-2"] = threading.Event()
    ledger.gates["sy-d-2"].set()
    try:
        telemetry._owing_ended("sy-d-1", _reclaim_labels("Stalled"), False, stay)
        telemetry._owing_ended("sy-d-2", _reclaim_labels("Queued"), False, stay)
        assert not telemetry.reclaimed(0.8)
        assert telemetry.job_outcomes.value(outcome="failed", reason="Stalled") == 1
        assert telemetry.job_outcomes.value(outcome="failed", reason="Queued") == 0
    finally:
        stalled.set()
    assert telemetry.reclaimed(5)
    assert ledger.claimed == ["sy-d-1", "sy-d-2"]
    assert telemetry.job_outcomes.value(outcome="failed", reason="Stalled") == 1
    assert telemetry.job_outcomes.value(outcome="failed", reason="Queued") == 1


def test_a_late_deadline_never_releases_the_thread_on_its_next_job() -> None:
    """A claim's deadline firing after that claim returned (its thread on the next Job) does
    not give up the thread's place: no second thread claims the Jobs behind it."""
    telemetry = KernelTelemetry()
    held, returned = [True], [True]
    with telemetry._reclaimed:
        telemetry._reclaiming = 1
    telemetry._release_reclaimer(held, returned)
    assert held == [True]
    assert telemetry._reclaiming == 1
    telemetry._release_reclaimer(held, [False])
    assert held == [False]
    assert telemetry._reclaiming == 0


class _OwingGatedClaims(_GatedClaims):
    """Gated claims, recording the owed rows written (`_JOB_OWE`, seven parameters)."""

    def __init__(self, fail_owe: bool = False) -> None:
        super().__init__()
        self.owed: list[tuple[Any, ...]] = []
        self.fail_owe = fail_owe

    def __call__(self) -> Any:
        inner, ledger = super().__call__(), self

        class Conn:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, *exc: Any) -> None:
                return None

            def execute(self, sql: str, params: Any = ()) -> Any:
                if params and len(params) == 7:
                    if ledger.fail_owe:
                        raise RuntimeError("ledger unreachable")
                    ledger.owed.append(tuple(params))
                    return None
                return inner.execute(sql, params)

        return Conn()


@pytest.mark.parametrize("fail_owe", [False, True])
def test_jobs_waiting_on_stalled_reclaim_threads_at_shutdown_are_written_owed(
    monkeypatch: pytest.MonkeyPatch, fail_owe: bool
) -> None:
    """At drain, with every reclaiming thread stalled, a Job still waiting to be claimed again
    is written owed to the ledger (never counted unclaimed, never left only in memory), so the
    next kernel's sweep counts it; a write that fails leaves it waiting for its claim."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_RECLAIMERS", 1)
    monkeypatch.setattr(kernel_telemetry, "_RECLAIM_THREADS", 1)
    monkeypatch.setattr(kernel_telemetry, "OWE_DEADLINE_SECONDS", 0.2)
    ledger, telemetry = _OwingGatedClaims(fail_owe), KernelTelemetry()
    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": ledger}
    stalled = ledger.gates["sy-e-1"] = threading.Event()
    ledger.gates["sy-e-2"] = threading.Event()
    try:
        telemetry._owing_ended("sy-e-1", _reclaim_labels("Stalled"), False, stay)
        telemetry._owing_ended("sy-e-2", _reclaim_labels("Queued"), False, stay)
        telemetry.drain(1.0)
        assert telemetry.job_outcomes.value(outcome="failed", reason="Queued") == 0
        if fail_owe:
            assert ledger.owed == []
            assert [entry[0] for entry in telemetry._reclaims] == ["sy-e-2"]
        else:
            assert ledger.owed == [
                ("ws-a", "sy-e-2", "ITEM-1", "fixing", "failed", "Queued", False)
            ]
            assert not telemetry._reclaims
    finally:
        stalled.set()
        ledger.gates["sy-e-2"].set()
    assert telemetry.reclaimed(5)


@pytest.mark.parametrize("fail_owe", [False, True])
def test_a_reclaim_thread_returning_during_the_shutdown_write_never_claims_the_jobs_written(
    monkeypatch: pytest.MonkeyPatch, fail_owe: bool
) -> None:
    """At drain, a Job being written owed is out of the queue while it is written: a stalled
    reclaiming thread returning during the write never claims it (a failed claim counted here
    beside an owed row would count it twice; a claim holding its row would fail the write).
    Written, it is left to the sweep; a write that fails puts it back, and a thread started
    then claims it, so it is never stranded."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_RECLAIMERS", 1)
    monkeypatch.setattr(kernel_telemetry, "_RECLAIM_THREADS", 1)
    monkeypatch.setattr(kernel_telemetry, "OWE_DEADLINE_SECONDS", 0.2)
    ledger, telemetry = _OwingGatedClaims(), KernelTelemetry()
    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": ledger}
    stalled = ledger.gates["sy-e-1"] = threading.Event()
    queued = ledger.gates["sy-e-2"] = threading.Event()
    inner_call = ledger.__call__
    during: list[bool] = []

    class Ledger:
        def __call__(self) -> Any:
            conn = inner_call()
            execute = conn.execute

            def owe(sql: str, params: Any = ()) -> Any:
                if params and len(params) == 7:
                    # The stalled thread returns during the write.
                    stalled.set()
                    queued.set()
                    deadline = time.monotonic() + 2
                    while telemetry._reclaim_threads and time.monotonic() < deadline:
                        time.sleep(0.01)
                    during.append("sy-e-2" in ledger.claimed)
                    if fail_owe:
                        raise RuntimeError("ledger unreachable")
                    ledger.owed.append(tuple(params))
                    return None
                return execute(sql, params)

            conn.execute = owe
            return conn

    stay["_connect"] = Ledger()
    try:
        telemetry._owing_ended("sy-e-1", _reclaim_labels("Stalled"), False, stay)
        telemetry._owing_ended("sy-e-2", _reclaim_labels("Queued"), False, stay)
        telemetry.drain(5.0)
    finally:
        stalled.set()
        queued.set()
    assert telemetry.reclaimed(5)
    assert during == [False]
    if fail_owe:
        assert "sy-e-2" in ledger.claimed
        assert telemetry.job_outcomes.value(outcome="failed", reason="Queued") == 1
    else:
        assert "sy-e-2" not in ledger.claimed
        assert [row[1] for row in ledger.owed] == ["sy-e-2"]
        assert telemetry.job_outcomes.value(outcome="failed", reason="Queued") == 0


def test_the_shutdown_write_skips_a_job_whose_claim_is_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Job whose claim is in flight on a reclaiming thread (its row perhaps locked) is not
    written owed at drain: it stays waiting, so the write is never held by that row."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_RECLAIMERS", 1)
    monkeypatch.setattr(kernel_telemetry, "_RECLAIM_THREADS", 1)
    ledger, telemetry = _OwingGatedClaims(), KernelTelemetry()
    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": ledger}
    with telemetry._reclaimed:
        telemetry._claiming["sy-f-1"] = 1
        telemetry._reclaims.append(("sy-f-1", _reclaim_labels("Busy"), stay))
        telemetry._reclaims.append(("sy-f-2", _reclaim_labels("Free"), stay))
        telemetry._reclaiming = telemetry._reclaim_threads = 1  # no thread is started
    assert telemetry._owe_waiting(2.0) is True
    assert [row[1] for row in ledger.owed] == ["sy-f-2"]
    assert [entry[0] for entry in telemetry._reclaims] == ["sy-f-1"]


def test_a_shutdown_write_that_stalls_past_its_wait_puts_its_jobs_back_and_rolls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At drain, a shutdown write whose connection stalls past the time it is waited for is
    abandoned: its Jobs go back to wait for a reclaiming thread at once (never hidden until the
    writer ends), and when the connection resumes the write rolls back, leaving no owed row
    beside a Job a reclaiming thread may claim."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_RECLAIMERS", 1)
    monkeypatch.setattr(kernel_telemetry, "_RECLAIM_THREADS", 1)
    ledger, telemetry = _OwingGatedClaims(), KernelTelemetry()
    resume, ended = threading.Event(), threading.Event()
    rolled_back: list[bool] = []

    def connect() -> Any:
        resume.wait(5)  # the connection stalls
        rows: list[tuple[Any, ...]] = []

        class Conn:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, *exc: Any) -> None:
                rolled_back.append(exc[0] is not None)
                if exc[0] is None:
                    ledger.owed.extend(rows)  # committed
                ended.set()
                return None

            def execute(self, sql: str, params: Any = ()) -> Any:
                if params and len(params) == 7:
                    rows.append(tuple(params))
                return None

        return Conn()

    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": connect}
    with telemetry._reclaimed:
        telemetry._reclaims.append(("sy-g-1", _reclaim_labels("Stalled"), stay))
        telemetry._reclaiming = telemetry._reclaim_threads = 1  # no thread is started
    try:
        assert telemetry._owe_waiting(0.2) is False
        assert [entry[0] for entry in telemetry._reclaims] == ["sy-g-1"]
        assert not telemetry._owing_out
    finally:
        resume.set()
    assert ended.wait(5)
    assert rolled_back == [True]
    assert ledger.owed == []
    assert [entry[0] for entry in telemetry._reclaims] == ["sy-g-1"]


def test_a_shutdown_write_stalled_after_its_insert_puts_its_jobs_back_only_once_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At drain, a shutdown write that stalls after inserting an owed row (its transaction
    open, the row not yet rolled back) keeps that Job out of the reclaim queue past the time it
    is waited for: no reclaiming thread claims it beside an owed row that may still land. Once
    the write resumes it rolls back, and only then does the Job go back to wait for a claim."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_RECLAIMERS", 1)
    monkeypatch.setattr(kernel_telemetry, "_RECLAIM_THREADS", 1)
    ledger, telemetry = _OwingGatedClaims(), KernelTelemetry()
    resume, ended = threading.Event(), threading.Event()
    queued_at_rollback: list[list[str]] = []

    def connect() -> Any:
        rows: list[tuple[Any, ...]] = []

        class Conn:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, *exc: Any) -> None:
                with telemetry._reclaimed:
                    queued_at_rollback.append([entry[0] for entry in telemetry._reclaims])
                if exc[0] is None:
                    ledger.owed.extend(rows)  # committed
                ended.set()
                return None

            def execute(self, sql: str, params: Any = ()) -> Any:
                if params and len(params) == 7:
                    rows.append(tuple(params))
                    resume.wait(5)  # stalls with the owed row inserted, uncommitted
                return None

        return Conn()

    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": connect}
    with telemetry._reclaimed:
        telemetry._reclaims.append(("sy-h-1", _reclaim_labels("Stalled"), stay))
        telemetry._reclaiming = telemetry._reclaim_threads = 1  # no thread is started
    try:
        assert telemetry._owe_waiting(0.2) is False
        with telemetry._reclaimed:
            assert list(telemetry._reclaims) == []  # its transaction is still open
    finally:
        resume.set()
    assert ended.wait(5)
    assert queued_at_rollback == [[]]  # not put back before its rollback
    assert ledger.owed == []
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with telemetry._reclaimed:
            if [entry[0] for entry in telemetry._reclaims] == ["sy-h-1"]:
                break
        time.sleep(0.01)
    assert [entry[0] for entry in telemetry._reclaims] == ["sy-h-1"]


def test_a_shutdown_write_stalled_in_its_first_insert_puts_back_the_jobs_not_yet_inserted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At drain, a shutdown write that stalls inserting its first owed row withholds only that
    Job past the time it is waited for: the Jobs on the same connection whose insert it has not
    begun go back to wait for a reclaiming thread at once, never hidden until the writer ends.
    Once it resumes it rolls back, and the stalled Job goes back too, no owed row left."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "_RECLAIMERS", 1)
    monkeypatch.setattr(kernel_telemetry, "_RECLAIM_THREADS", 1)
    ledger, telemetry = _OwingGatedClaims(), KernelTelemetry()
    resume, ended = threading.Event(), threading.Event()
    inserted: list[str] = []

    def connect() -> Any:
        rows: list[tuple[Any, ...]] = []

        class Conn:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, *exc: Any) -> None:
                if exc[0] is None:
                    ledger.owed.extend(rows)  # committed
                ended.set()
                return None

            def execute(self, sql: str, params: Any = ()) -> Any:
                if params and len(params) == 7:
                    inserted.append(str(params[1]))
                    rows.append(tuple(params))
                    resume.wait(5)  # the first insert stalls
                return None

        return Conn()

    stay = {"tenant": "ws-a", "item": "ITEM-1", "state": "fixing", "_connect": connect}
    with telemetry._reclaimed:
        for name in ("sy-i-1", "sy-i-2", "sy-i-3"):
            telemetry._reclaims.append((name, _reclaim_labels("Stalled"), stay))
        telemetry._reclaiming = telemetry._reclaim_threads = 1  # no thread is started
    try:
        assert telemetry._owe_waiting(0.2) is False
        with telemetry._reclaimed:
            assert sorted(entry[0] for entry in telemetry._reclaims) == ["sy-i-2", "sy-i-3"]
            assert not telemetry._owing_out
    finally:
        resume.set()
    assert ended.wait(5)
    assert inserted == ["sy-i-1"]  # abandoned: no further insert
    assert ledger.owed == []
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with telemetry._reclaimed:
            if len(telemetry._reclaims) == 3:
                break
        time.sleep(0.01)
    assert sorted(entry[0] for entry in telemetry._reclaims) == ["sy-i-1", "sy-i-2", "sy-i-3"]
