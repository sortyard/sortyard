"""The kernel's traces reach a collector that is only on the tailnet, through a proxy (12-08).

Seen on pegasus: the SigNoz ingest (https://signoz.ts.noncelogic.com) is reached only over the
tailnet, and the cluster's network is not on it; the install's tailnet node offers an HTTP
proxy instead. With `SORTYARD_OTLP_PROXY` (chart `observability.otlpProxy`) naming it, the
kernel sends each item's trace through that proxy, and nothing else of the kernel's does.

The collector here has a name only the proxy knows (`collector.invalid`), so a span that
arrives went through the proxy; NO_PROXY names it too, and the proxy is used all the same.
"""

from __future__ import annotations

import asyncio
import http.server
import pathlib
import threading
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from sortyard import telemetry
from tests.fake_otlp import collecting
from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, world
from tests.test_chart import HELM, component, containers, env_of, kernel_values, render

ITEM = "PROXIED-1"
NAME = "collector.invalid"  # resolves nowhere: only the proxy maps it to the collector


class _Forward(http.server.BaseHTTPRequestHandler):
    """A forward HTTP proxy: an absolute-URL POST to `collector.invalid` goes on to the
    collector, and a CONNECT is recorded and refused."""

    seen: list[str]
    target: list[str]

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.seen.append(f"POST {self.path}")
        url = urllib.parse.urlsplit(self.path)
        assert url.hostname == NAME, self.path
        onward = self.target[0] + url.path
        kept = {"Content-Type": self.headers.get("Content-Type") or "application/json"}
        request = urllib.request.Request(onward, data=body, method="POST", headers=kept)
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with direct.open(request, timeout=10) as reply:
            answer, status = reply.read(), reply.status
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def do_CONNECT(self) -> None:
        self.seen.append(f"CONNECT {self.path}")
        self.send_response(502)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        return None


@contextmanager
def forwarding(target: str = "") -> Iterator[tuple[str, list[str]]]:
    seen: list[str] = []
    handler = type("Forward", (_Forward,), {"seen": seen, "target": [target]})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


@requires_postgres
def test_an_items_trace_goes_through_the_proxy_the_kernel_is_given(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_PROXY", f"{NAME},127.0.0.1,localhost")  # not to be followed

    async def scenario() -> None:
        with collecting() as otlp, forwarding(otlp.url) as (proxy, seen):
            port = urllib.parse.urlsplit(otlp.url).port
            async with world(tmp_path, adopted=None) as w:
                w.env["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"http://{NAME}:{port}"
                w.env["SORTYARD_OTLP_PROXY"] = proxy
                w.held.add(ITEM)  # the pod does not run its worker
                assert w.admit(ITEM).status == 201
                service = Service(w)
                try:
                    await drive(w, service, lambda: bool(w.cluster.names("job")), "the build")
                    body = {"answer": "withdraw", "reason": "the trace is what is checked"}
                    asked = w.api.ws("POST", f"/items/{ITEM}/requests", "operator", body)
                    assert asked.status == 202, asked.body
                    await drive(w, service, lambda: w.states()[ITEM] == "withdrawn", "withdrawn")
                    await drive(w, service, lambda: bool(otlp.spans), "the trace")
                finally:
                    await service.kill()
                assert otlp.violations == []
                assert [s for s in otlp.spans if s.parent is None], otlp.spans
                # The kernel's metrics (SY-DEC-036 item 13) go the same way, to /v1/metrics.
                assert otlp.points, "no metric point went through the proxy"
                assert set(seen) == {
                    f"POST http://{NAME}:{port}/v1/traces",
                    f"POST http://{NAME}:{port}/v1/metrics",
                }, seen

    asyncio.run(scenario())


def test_an_https_collector_is_reached_by_a_connect_through_the_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SigNoz's ingest is https: the export asks the proxy for a tunnel to it (CONNECT), and
    NO_PROXY does not send it around the proxy."""
    monkeypatch.setenv("NO_PROXY", NAME)
    with forwarding() as (proxy, seen):
        tracer = telemetry.Tracer("sortyard-kernel", f"https://{NAME}/v1/traces", proxy=proxy)
        now = datetime.now(UTC)
        tracer.span("item", trace="a" * 32, span="b" * 16, start=now, end=now, attributes={})
        tracer.flush()  # the tunnel is refused here: logged and kept, never raised
    assert seen == [f"CONNECT {NAME}:443"]
    assert (tracer.failed, tracer.dropped, tracer.exported) == (1, 0, 0)
    # The span is still queued for the next send, not discarded.
    assert [span["spanId"] for span in tracer._outbox] == ["b" * 16]


@pytest.mark.skipif(HELM is None, reason="helm not on PATH (CI sets SORTYARD_REQUIRE_HELM)")
def test_the_proxy_is_a_value_set_on_the_kernel(tmp_path: pathlib.Path) -> None:
    """Chart `observability.otlpProxy`: the kernel's SORTYARD_OTLP_PROXY, and no one else's."""
    docs = render(*kernel_values(tmp_path))
    kernel_env = env_of(containers(component(docs, "Deployment", "kernel"))["kernel"])
    assert "SORTYARD_OTLP_PROXY" not in kernel_env
    proxy = "http://sortyard-tailnet:1055"
    docs = render(*kernel_values(tmp_path), "--set", f"observability.otlpProxy={proxy}")
    kernel_env = env_of(containers(component(docs, "Deployment", "kernel"))["kernel"])
    assert kernel_env["SORTYARD_OTLP_PROXY"] == {"name": "SORTYARD_OTLP_PROXY", "value": proxy}
    api = containers(component(docs, "Deployment", "api"))["api"]
    assert "SORTYARD_OTLP_PROXY" not in env_of(api)


def test_an_https_export_through_the_proxy_names_the_collector_as_its_host() -> None:
    """Seen on pegasus 12-08: an export pointed at the proxy carried Host sortyard-tailnet:1055,
    and the tailnet's gateway answered 404 ("fault filter abort"). The Host the collector gets,
    inside the tunnel, is the collector's own."""
    tracer = telemetry.Tracer(
        "sortyard-kernel", f"https://{NAME}/v1/traces", proxy="http://sortyard-tailnet:1055"
    )
    request = tracer.request([])
    assert request.get_header("Host") == NAME
    assert request.host == "sortyard-tailnet:1055"  # the connection goes to the proxy
    direct = telemetry.Tracer("sortyard-kernel", f"https://{NAME}/v1/traces").request([])
    assert direct.get_header("Host") is None  # set by urllib from the URL, as before


def test_a_configured_host_header_does_not_replace_the_collectors_through_the_proxy() -> None:
    tracer = telemetry.Tracer(
        "sortyard-kernel",
        f"https://{NAME}/v1/traces",
        headers={"Host": "sortyard-tailnet:1055"},
        proxy="http://sortyard-tailnet:1055",
    )
    request = tracer.request([])
    sent = {k.lower(): v for k, v in request.header_items()}
    assert sent["host"] == NAME
