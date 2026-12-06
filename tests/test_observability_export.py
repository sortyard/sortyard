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
import pathlib
import re
import socket
import threading
import time
import types
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from sortyard import telemetry
from sortyard.api import auth
from sortyard.lane.jobs import BRIEF_KEY, FAILED, RUNNING, SUCCEEDED, JobsError, JobStatus
from sortyard.lane.worker import item_label
from sortyard.services.kernel_telemetry import KernelTelemetry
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
    """A collector answering with an endless body has at most REPLY_BYTES of it read: the
    export counts, and the process's memory holds no more of the reply than that."""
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
        assert tracer.exported.value() == 1
        assert sum(read) <= module.REPLY_BYTES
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
        assert 'operation="getProjectQueue",project="",status="401"} 4' in text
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

        # One span per request; the caller's trace context is carried.
        (tracer,) = [t for t in made if t.service == "sortyard-api"]
        spans = tracer.spans()
        assert sum(1 for s in spans if s["name"] == "getProjectQueue") == 10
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
        (joined,) = [s for s in spans if s.get("parentSpanId") == "2" * 16]
        assert joined["traceId"] == "1" * 32 and joined["name"] == "getProjectQueue"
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
        # sortyard.transition_counted: the highest sequence of each item claimed for counting.
        self.counted: dict[str, int] = {}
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
                row = (*held, entered, since)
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
    def __init__(self, row: tuple[Any, ...] | None) -> None:
        self._row = row

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row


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


def test_a_job_whose_end_cannot_be_read_is_deleted_all_the_same() -> None:
    """Both reads of a Job's end fail: the Job (a cancelled worker) goes anyway, uncounted."""
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    name, readable = f"sy-{label}-3", f"sy-{label}-2"

    class ReadsAway(FakeJobs):
        """The cluster lists the item's Jobs but answers no read of one."""

        def status(self, name: str) -> JobStatus | None:
            if name == readable:
                return super().status(name)
            raise JobsError("GET pods answered 503")

        def get(self, name: str) -> dict[str, Any] | None:
            raise JobsError("GET job answered 503")

    jobs = ReadsAway()
    jobs.jobs[name] = JobStatus(FAILED, reason="DeadlineExceeded")
    jobs.jobs[readable] = JobStatus(SUCCEEDED)
    telemetry.jobs(jobs).delete_earlier(label, 4)  # type: ignore[arg-type]
    assert not jobs.jobs
    assert name in jobs.secrets_deleted
    assert telemetry.job_outcomes.value(outcome="succeeded", reason="unknown") == 1
    assert telemetry.job_outcomes.value(outcome="failed", reason="DeadlineExceeded") == 0


def test_a_job_its_cleanup_lists_as_failed_is_counted_with_its_reason_though_no_read_is_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stay timed out before any look saw the Job fail; the next dispatch's cleanup lists
    it failed. Its every read fails, or no reader can start: its failure and the cluster's
    reason are counted all the same, from the listing, once, and the Job goes."""
    from sortyard.services import kernel_telemetry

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

    for readers in (True, False):
        telemetry, ledger, jobs = KernelTelemetry(), FakeLedger(), ListsOnly()
        connect: Any = ledger
        counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
        ledger.stages[3] = "building"
        jobs.jobs[failed] = JobStatus(FAILED, reason="BackoffLimitExceeded")
        jobs.jobs[running] = JobStatus(RUNNING)
        if not readers:  # every reader slot of the process taken
            monkeypatch.setattr(kernel_telemetry, "_READER_SLOTS", threading.BoundedSemaphore(1))
            kernel_telemetry._READER_SLOTS.acquire()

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
        monkeypatch.undo()


def test_a_stalled_read_holds_no_job_of_a_cleanup_past_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read of one Job's end stalls: every Job of the cleanup is deleted once the read
    deadline passes, and the stalled one is counted when its read comes back."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "READ_SECONDS", 0.2)
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    stalled, other = f"sy-{label}-1", f"sy-{label}-2"
    release = threading.Event()

    class Stalled(FakeJobs):
        def status(self, name: str) -> JobStatus | None:
            status = super().status(name)
            if name == stalled:
                release.wait(10)
            return status

    jobs = Stalled()
    jobs.jobs[stalled] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    jobs.jobs[other] = JobStatus(SUCCEEDED)
    began = time.monotonic()
    telemetry.jobs(jobs).delete_earlier(label, 4)  # type: ignore[arg-type]
    assert time.monotonic() - began < 5
    assert not jobs.jobs  # both deleted while the read was still stalled
    assert telemetry.job_outcomes.value(outcome="succeeded", reason="unknown") == 1
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if telemetry.job_outcomes.value(outcome="failed", reason="BackoffLimitExceeded") == 1:
            break
        time.sleep(0.01)
    assert telemetry.job_outcomes.value(outcome="failed", reason="BackoffLimitExceeded") == 1


def test_a_stalled_read_holds_no_other_jobs_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    """One Job's read stalls: the other Job of the cleanup is deleted as soon as its own read
    is back, not when the read deadline passes."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "READ_SECONDS", 30.0)
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    stalled, other = f"sy-{label}-1", f"sy-{label}-2"
    release, other_gone = threading.Event(), threading.Event()

    class Stalled(FakeJobs):
        def status(self, name: str) -> JobStatus | None:
            status = super().status(name)
            if name == stalled:
                release.wait(10)
            return status

        def delete_job(self, name: str) -> None:
            super().delete_job(name)
            if name == other:
                other_gone.set()

    jobs = Stalled()
    jobs.jobs[stalled] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    jobs.jobs[other] = JobStatus(SUCCEEDED)
    cleanup = threading.Thread(
        target=telemetry.jobs(jobs).delete_earlier,  # type: ignore[arg-type]
        args=(label, 4),
    )
    cleanup.start()
    assert other_gone.wait(5)  # while the stalled read still holds
    assert stalled in jobs.jobs
    release.set()
    cleanup.join(5)
    assert not jobs.jobs
    assert telemetry.job_outcomes.value(outcome="failed", reason="BackoffLimitExceeded") == 1


def test_a_cleanup_with_no_reader_thread_deletes_its_jobs_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No thread can be started to read the Jobs: they are deleted all the same, at once."""
    from sortyard.services import kernel_telemetry

    class Refused:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    telemetry = KernelTelemetry()
    monkeypatch.setattr(kernel_telemetry, "READ_SECONDS", 30.0)
    real = threading
    monkeypatch.setattr(
        kernel_telemetry,
        "threading",
        types.SimpleNamespace(
            Thread=Refused,
            Condition=real.Condition,
            Lock=real.Lock,
            current_thread=real.current_thread,
        ),
    )
    label = item_label("ws-a", "ITEM-9")
    jobs = FakeJobs()
    for n in (1, 2, 3):
        jobs.jobs[f"sy-{label}-{n}"] = JobStatus(SUCCEEDED)
    began = time.monotonic()
    telemetry.jobs(jobs).delete_earlier(label, 4)  # type: ignore[arg-type]
    assert time.monotonic() - began < 5
    assert not jobs.jobs
    slots = kernel_telemetry._READER_SLOTS
    assert slots._value == kernel_telemetry._READERS_ALL


def test_a_cleanup_with_no_reader_slot_free_deletes_its_jobs_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every reader slot of the process is held (stalled reads of other cleanups): this
    cleanup starts no thread and deletes its Jobs at once."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "READ_SECONDS", 30.0)
    monkeypatch.setattr(kernel_telemetry, "_READER_SLOTS", threading.BoundedSemaphore(1))
    kernel_telemetry._READER_SLOTS.acquire()
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    jobs = FakeJobs()
    jobs.jobs[f"sy-{label}-1"] = JobStatus(SUCCEEDED)
    began = time.monotonic()
    telemetry.jobs(jobs).delete_earlier(label, 4)  # type: ignore[arg-type]
    assert time.monotonic() - began < 5
    assert not jobs.jobs


def test_a_cleanup_reads_on_a_bounded_number_of_threads() -> None:
    from sortyard.services import kernel_telemetry

    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    readers: set[str] = set()

    class Counted(FakeJobs):
        def status(self, name: str) -> JobStatus | None:
            readers.add(threading.current_thread().name + str(threading.get_ident()))
            return super().status(name)

    jobs = Counted()
    for n in range(1, 41):
        jobs.jobs[f"sy-{label}-{n}"] = JobStatus(SUCCEEDED)
    telemetry.jobs(jobs).delete_earlier(label, 41)  # type: ignore[arg-type]
    assert not jobs.jobs
    assert len(readers) <= kernel_telemetry._READERS
    assert telemetry.job_outcomes.value(outcome="succeeded", reason="unknown") == 40


def test_each_secret_of_a_cleanup_is_deleted_once() -> None:
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    jobs = FakeJobs()
    names = [f"sy-{label}-{n}" for n in (1, 2)]
    for name in names:
        jobs.jobs[name] = JobStatus(SUCCEEDED)
    telemetry.jobs(jobs).delete_earlier(label, 4)  # type: ignore[arg-type]
    assert not jobs.jobs
    assert sorted(jobs.secrets_deleted) == names  # none of them twice


def test_one_refused_job_keeps_no_other_jobs_secret_or_delete_waiting() -> None:
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    first, second, third = (f"sy-{label}-{n}" for n in (1, 2, 3))

    class Refusing(FakeJobs):
        def status(self, name: str) -> JobStatus | None:
            if name == first:
                raise JobsError("GET pods answered 503")
            return super().status(name)

        def get(self, name: str) -> dict[str, Any] | None:
            raise JobsError("GET job answered 503")

        def delete_secret(self, name: str) -> None:
            if name == first:
                raise JobsError("DELETE secrets answered 503")
            super().delete_secret(name)

        def delete_job(self, name: str) -> None:
            if name == second:
                raise JobsError("DELETE jobs answered 503")
            super().delete_job(name)

    jobs = Refusing()
    for name in (first, second, third):
        jobs.jobs[name] = JobStatus(SUCCEEDED)
        jobs.secrets.add(name)
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    with pytest.raises(JobsError):
        counted.delete_earlier(label, 4)
    # The unread third went all the same; the first, whose Secret could not be deleted, goes
    # too (no Secret request holds a Job's delete, nor is tried again before it): its Secret,
    # still there once the Jobs are gone, is owed, and the refused second stays for the retry.
    assert sorted(jobs.jobs) == [second]
    assert jobs.secrets == {first}
    assert sorted(jobs.secrets_deleted) == [second, third]  # the third's not again: it stayed gone
    with pytest.raises(JobsError):
        counted.delete_earlier(label, 4)
    assert second in jobs.earlier(label, 4)
    assert first in counted._owed  # type: ignore[attr-defined]  # still owed: this item's retry tries it every time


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


def test_an_unread_jobs_secret_goes_before_the_next_job_is_read() -> None:
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    first, second = (f"sy-{label}-{n}" for n in (1, 2))
    calls: list[tuple[str, str]] = []
    revoked = threading.Event()

    class Away(FakeJobs):
        def status(self, name: str) -> JobStatus | None:
            if name == second:  # a read that waits: the first's Secret goes all the same
                revoked.wait(1)
            calls.append(("read", name))
            if name == first:
                raise JobsError("GET pods answered 503")
            return super().status(name)

        def get(self, name: str) -> dict[str, Any] | None:
            raise JobsError("GET job answered 503")

        def delete_secret(self, name: str) -> None:
            calls.append(("secret", name))
            super().delete_secret(name)
            if name == first:
                revoked.set()

    jobs = Away()
    for name in (first, second):
        jobs.jobs[name] = JobStatus(SUCCEEDED)
    telemetry.jobs(jobs).delete_earlier(label, 4)  # type: ignore[arg-type]
    assert calls.index(("secret", first)) < calls.index(("read", second))
    assert not jobs.jobs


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
            if "transition_counted" not in sql and "r.sequence - 1" not in sql:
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


def test_a_secret_a_launch_retry_recreates_while_its_job_stands_goes_after_the_job() -> None:
    """A cleanup deletes the Secrets first and then waits on its reads while the Jobs stand: a
    launch's retry in that time, up to the moment the Job goes, recreates a missing Secret; it
    is deleted once the Job is gone, and no Secret is read before every Job went."""
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    first, second, third = (f"sy-{label}-{n}" for n in (3, 4, 2))
    calls: list[tuple[str, str]] = []

    class Retried(FakeJobs):
        def status(self, name: str) -> JobStatus | None:
            if name == first:  # a launch's retry, while the cleanup reads
                self.launch({"metadata": {"name": first}}, brief={}, token=str, stamp="")
            return super().status(name)

        def secret_minted(self, name: str) -> str | None:
            assert not self.jobs, "a Secret read before every Job went"
            return super().secret_minted(name)

        def delete_secret(self, name: str) -> None:
            calls.append(("secret", name))
            super().delete_secret(name)

        def delete_job(self, name: str) -> None:
            calls.append(("job", name))
            if name == second:  # a launch's retry, right before the Job goes
                self.secrets.add(second)
            super().delete_job(name)

    jobs = Retried()
    for name in (first, second, third):
        jobs.jobs[name] = JobStatus(SUCCEEDED)
        jobs.secrets.add(name)
    telemetry.jobs(jobs).delete_earlier(label, 5)  # type: ignore[arg-type]
    assert not jobs.jobs and not jobs.secrets
    assert calls.count(("secret", third)) == 1  # not put back: not deleted twice
    for name in (first, second):
        assert calls.index(("secret", name)) < calls.index(("job", name))
        assert calls.index(("job", name)) < calls.index(
            ("secret", name), calls.index(("secret", name)) + 1
        )


def test_a_secret_put_back_goes_even_when_its_jobs_configmap_delete_fails() -> None:
    """The Job goes and then its ConfigMap, which fails: the cleanup fails (and is retried), but
    the Secret a launch's retry put back while the Job stood is still looked for and deleted."""
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"

    class ConfigMapRefused(FakeJobs):
        def delete_job(self, name: str) -> None:
            self.secrets.add(name)  # a launch's retry, right before the Job goes
            super().delete_job(name)  # the Job is gone
            raise JobsError("DELETE configmaps answered 500")

    jobs = ConfigMapRefused()
    jobs.jobs[name] = JobStatus(SUCCEEDED)
    jobs.secrets.add(name)
    with pytest.raises(JobsError, match="configmaps"):
        telemetry.jobs(jobs).delete_earlier(label, 5)  # type: ignore[arg-type]
    assert not jobs.jobs and not jobs.secrets
    assert jobs.secrets_deleted == [name, name]


def test_a_stalled_secret_read_after_the_jobs_go_holds_no_other_secrets_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the Jobs are gone their Secrets are read side by side: one stalled read holds no
    other Secret's delete, and past `READ_SECONDS` the stalled one is deleted unread."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "READ_SECONDS", 0.5)
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    stalled, later = (f"sy-{label}-{n}" for n in (2, 3))
    release = threading.Event()
    deleted: dict[str, float] = {}

    class Stalled(FakeJobs):
        def secret_minted(self, name: str) -> str | None:
            if name == stalled:
                release.wait(10)
            return super().secret_minted(name)

        def delete_job(self, name: str) -> None:
            self.secrets.add(name)  # a launch's retry, right before the Job goes
            super().delete_job(name)

        def delete_secret(self, name: str) -> None:
            deleted[name] = time.monotonic()
            super().delete_secret(name)

    jobs = Stalled()
    for name in (stalled, later):
        jobs.jobs[name] = JobStatus(SUCCEEDED)
        jobs.secrets.add(name)
    start = time.monotonic()
    try:
        telemetry.jobs(jobs).delete_earlier(label, 5)  # type: ignore[arg-type]
        assert time.monotonic() - start < 5
        assert not jobs.jobs and not jobs.secrets
        assert deleted[later] - start < 0.4  # not held by the stalled read
    finally:
        release.set()


def test_a_secret_whose_delete_fails_after_its_job_went_goes_on_the_retry() -> None:
    """A Secret put back while its Job stood whose delete then fails has no Job to list it by:
    the cleanup fails, and its retry deletes the Secret first."""
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-3"

    class Refused(FakeJobs):
        refuse = False

        def delete_job(self, name: str) -> None:
            self.secrets.add(name)  # a launch's retry, right before the Job goes
            self.refuse = True
            super().delete_job(name)

        def delete_secret(self, name: str) -> None:
            if self.refuse:
                raise JobsError("DELETE secrets answered 500")
            super().delete_secret(name)

    jobs = Refused()
    jobs.jobs[name] = JobStatus(SUCCEEDED)
    jobs.secrets.add(name)
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    with pytest.raises(JobsError, match="secrets"):
        counted.delete_earlier(label, 5)
    assert not jobs.jobs and jobs.secrets == {name}
    jobs.refuse = False
    counted.delete_earlier(label, 5)
    assert not jobs.secrets


def test_a_stalled_unread_secret_delete_holds_no_other_secrets_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past `READ_SECONDS` the put-back Secrets not yet seen to are deleted unread side by side:
    one stalled delete holds no other's; the stalled one is owed and the cleanup fails, so its
    retry deletes it first."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "READ_SECONDS", 0.3)
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    stalled, later = (f"sy-{label}-{n}" for n in (2, 3))
    release = threading.Event()
    deleted: dict[str, float] = {}

    class Stalled(FakeJobs):
        put_back = False

        def secret_minted(self, name: str) -> str | None:
            release.wait(10)  # every read stalls: each Secret is deleted unread
            return super().secret_minted(name)

        def delete_job(self, name: str) -> None:
            self.secrets.add(name)  # a launch's retry, right before the Job goes
            super().delete_job(name)
            self.put_back = True

        def delete_secret(self, name: str) -> None:
            if self.put_back and name == stalled and not release.is_set():
                release.wait(10)
                raise JobsError("DELETE secrets timed out")
            deleted[name] = time.monotonic()
            super().delete_secret(name)

    jobs = Stalled()
    for name in (stalled, later):
        jobs.jobs[name] = JobStatus(SUCCEEDED)
        jobs.secrets.add(name)
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            counted.delete_earlier(label, 5)
        assert time.monotonic() - start < 2
        assert later not in jobs.secrets and stalled in jobs.secrets
        assert deleted[later] - start < 0.6 + 0.2  # not held by the stalled delete
    finally:
        release.set()
    counted.delete_earlier(label, 5)  # the retry: the owed Secret goes first
    assert not jobs.secrets


def test_a_failed_put_back_delete_skips_no_unread_ones_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One put-back Secret whose delete fails holds no delete of another past `READ_SECONDS`:
    the unread one is deleted all the same, and the cleanup fails for the refused one."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "READ_SECONDS", 0.3)
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    refused, stalled = (f"sy-{label}-{n}" for n in (2, 3))
    release = threading.Event()

    class Mixed(FakeJobs):
        put_back = False

        def secret_minted(self, name: str) -> str | None:
            if name == stalled:
                release.wait(10)
            return super().secret_minted(name)

        def delete_job(self, name: str) -> None:
            self.secrets.add(name)  # a launch's retry, right before the Job goes
            super().delete_job(name)
            self.put_back = True

        def delete_secret(self, name: str) -> None:
            if self.put_back and name == refused:
                raise JobsError("DELETE secrets answered 500")
            super().delete_secret(name)

    jobs = Mixed()
    for name in (refused, stalled):
        jobs.jobs[name] = JobStatus(SUCCEEDED)
        jobs.secrets.add(name)
    try:
        with pytest.raises(JobsError, match="secrets"):
            telemetry.jobs(jobs).delete_earlier(label, 5)  # type: ignore[arg-type]
        assert jobs.secrets == {refused}  # the unread one went all the same
    finally:
        release.set()


def test_a_failed_unthreaded_secret_delete_skips_no_later_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no reader nor deleter thread free, the put-back Secrets are deleted one by one: one
    refused skips none after it."""
    from sortyard.services import kernel_telemetry

    readers, deleters = threading.BoundedSemaphore(1), threading.BoundedSemaphore(1)
    readers.acquire()
    deleters.acquire()
    monkeypatch.setattr(kernel_telemetry, "_READER_SLOTS", readers)
    monkeypatch.setattr(kernel_telemetry, "_DELETER_SLOTS", deleters)
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    refused, later = (f"sy-{label}-{n}" for n in (2, 3))

    class Refused(FakeJobs):
        put_back = False

        def delete_job(self, name: str) -> None:
            self.secrets.add(name)  # a launch's retry, right before the Job goes
            super().delete_job(name)
            self.put_back = True

        def delete_secret(self, name: str) -> None:
            if self.put_back and name == refused:
                raise JobsError("DELETE secrets answered 500")
            super().delete_secret(name)

    jobs = Refused()
    for name in (refused, later):
        jobs.jobs[name] = JobStatus(SUCCEEDED)
        jobs.secrets.add(name)
    with pytest.raises(JobsError, match="secrets"):
        telemetry.jobs(jobs).delete_earlier(label, 5)  # type: ignore[arg-type]
    assert not jobs.jobs and jobs.secrets == {refused}


def test_a_stalled_owed_secret_delete_holds_no_other_items_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Secret owed by one item's cleanup is deleted beside the next cleanup's work: when its
    delete stalls, another item's Secret and Job go at once, and that cleanup neither waits on
    it nor fails for it; the owed one stays owed, and its own item's retry deletes it."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "READ_SECONDS", 0.3)
    telemetry = KernelTelemetry()
    owed = f"sy-{item_label('ws-a', 'ITEM-9')}-3"
    other_label = item_label("ws-a", "ITEM-7")
    other = f"sy-{other_label}-2"
    release = threading.Event()
    gone: dict[str, float] = {}

    class Owing(FakeJobs):
        refuse = False
        stall = False

        def delete_job(self, name: str) -> None:
            if name == owed:
                self.secrets.add(name)  # a launch's retry, right before the Job goes
                self.refuse = True
            gone[name] = time.monotonic()
            super().delete_job(name)

        def delete_secret(self, name: str) -> None:
            if name == owed and self.stall:
                release.wait(10)
            if name == owed and self.refuse:
                raise JobsError("DELETE secrets answered 500")
            super().delete_secret(name)

    jobs = Owing()
    jobs.jobs[owed] = JobStatus(SUCCEEDED)
    jobs.secrets.add(owed)
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    with pytest.raises(JobsError, match="secrets"):
        counted.delete_earlier(item_label("ws-a", "ITEM-9"), 5)
    jobs.stall = True
    jobs.jobs[other] = JobStatus(SUCCEEDED)
    jobs.secrets.add(other)
    start = time.monotonic()
    try:
        counted.delete_earlier(other_label, 5)  # no error of another item's fails it
        assert time.monotonic() - start < kernel_telemetry.READ_SECONDS
        assert gone[other] - start < 0.2  # not held by the stalled owed delete
        assert other not in jobs.secrets and other not in jobs.jobs
        counted.delete_earlier(other_label, 5)  # a stalled orphan is not started twice
        assert counted._deleting == {owed}  # type: ignore[attr-defined]
    finally:
        release.set()
    jobs.stall = jobs.refuse = False
    counted.delete_earlier(item_label("ws-a", "ITEM-9"), 5)  # its own retry: the owed one goes
    assert not jobs.secrets


def test_a_stalled_secret_delete_holds_no_other_jobs_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleanup's Secret deletes run side by side: one that stalls holds neither another
    Secret's delete nor another Job's; its own Job goes at the deadline all the same (a
    cancelled worker never runs on), its Secret owed, and the cleanup fails so it is retried."""
    from sortyard.services import kernel_telemetry

    monkeypatch.setattr(kernel_telemetry, "READ_SECONDS", 0.3)
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    first, second = (f"sy-{label}-{n}" for n in (1, 2))
    release = threading.Event()
    gone: dict[str, float] = {}

    class Stalling(FakeJobs):
        stall = True

        def delete_secret(self, name: str) -> None:
            if name == first and self.stall:
                release.wait(10)
            super().delete_secret(name)

        def delete_job(self, name: str) -> None:
            gone[name] = time.monotonic()
            super().delete_job(name)

    jobs = Stalling()
    for name in (first, second):
        jobs.jobs[name] = JobStatus(SUCCEEDED)
        jobs.secrets.add(name)
    counted = telemetry.jobs(jobs)  # type: ignore[arg-type]
    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            counted.delete_earlier(label, 4)
        assert time.monotonic() - start < 2
        assert gone[second] - start < 0.2  # not held by the first's stalled Secret delete
        assert second not in jobs.secrets
        assert first in gone  # its own Job went at the deadline all the same
        assert not jobs.jobs
    finally:
        release.set()
    jobs.stall = False
    jobs.secrets.add(first)  # still there for the retry, which deletes it
    counted.delete_earlier(label, 4)
    assert not jobs.secrets


def test_an_unthreaded_secret_waits_on_no_stalled_job_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no deleter thread free, a cleanup's Secret is deleted (then its Job) without
    waiting on the Job's stalled telemetry read; the read, back later, still counts the Job,
    its labels read off the cleanup's thread."""
    from sortyard.services import kernel_telemetry

    deleters = threading.BoundedSemaphore(1)
    deleters.acquire()
    monkeypatch.setattr(kernel_telemetry, "_DELETER_SLOTS", deleters)
    telemetry = KernelTelemetry()
    label = item_label("ws-a", "ITEM-9")
    name = f"sy-{label}-2"
    reading, release = threading.Event(), threading.Event()

    class Stalled(FakeJobs):
        def status(self, job: str) -> JobStatus | None:
            got = super().status(job)  # read before the Job goes; back only once released
            reading.set()
            release.wait(10)
            return got

    jobs = Stalled()
    jobs.jobs[name] = JobStatus(FAILED, reason="BackoffLimitExceeded")
    jobs.secrets.add(name)
    started = time.monotonic()
    telemetry.jobs(jobs).delete_earlier(label, 5)  # type: ignore[arg-type]
    assert time.monotonic() - started < kernel_telemetry.READ_SECONDS
    assert jobs.secrets_deleted == [name] and not jobs.jobs
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not telemetry.job_outcomes.value(
        project="unknown",
        lane="unknown",
        stage="unknown",
        outcome="failed",
        reason="BackoffLimitExceeded",
    ):
        time.sleep(0.01)
    assert telemetry.settled(5)
    assert (
        telemetry.job_outcomes.value(
            project="unknown",
            lane="unknown",
            stage="unknown",
            outcome="failed",
            reason="BackoffLimitExceeded",
        )
        == 1
    )
