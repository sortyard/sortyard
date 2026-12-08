"""The kernel's traces reach a collector that is only on the tailnet, through a proxy (12-08).

Seen on pegasus: the SigNoz ingest (https://signoz.ts.noncelogic.com) is reached only over the
tailnet, and the cluster's network is not on it; the install's tailnet node offers an HTTP
proxy instead. With `SORTYARD_OTLP_PROXY` (chart `observability.otlpProxy`) naming it, the
kernel sends each item's trace through that proxy, and nothing else of the kernel's does.
"""

from __future__ import annotations

import asyncio
import http.server
import pathlib
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from tests.fake_otlp import collecting
from tests.pg import requires_postgres
from tests.runtime_harness import Service, drive, world
from tests.test_chart import component, containers, env_of, kernel_values, render

ITEM = "PROXIED-1"


class _Forward(http.server.BaseHTTPRequestHandler):
    """A forward HTTP proxy: a request for an absolute URL is sent on to that URL as it came,
    and its path recorded."""

    seen: list[str]

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.seen.append(self.path)
        kept = {k: v for k, v in self.headers.items() if k.lower() in ("content-type",)}
        request = urllib.request.Request(self.path, data=body, method="POST", headers=kept)
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with direct.open(request, timeout=10) as reply:
            answer, status = reply.read(), reply.status
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args: object) -> None:
        return None


@contextmanager
def forwarding() -> Iterator[tuple[str, list[str]]]:
    seen: list[str] = []
    handler = type("Forward", (_Forward,), {"seen": seen})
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
    for name in ("no_proxy", "NO_PROXY"):  # the loopback collector is not exempt here
        monkeypatch.delenv(name, raising=False)

    async def scenario() -> None:
        with collecting() as otlp, forwarding() as (proxy, seen):
            async with world(tmp_path, adopted=None) as w:
                w.env["OTEL_EXPORTER_OTLP_ENDPOINT"] = otlp.url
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
                # Every export went through the proxy, to the collector's traces path.
                assert seen and all(path == otlp.url + "/v1/traces" for path in seen), seen

    asyncio.run(scenario())


def test_the_proxy_is_a_value_set_on_the_kernel(tmp_path: pathlib.Path) -> None:
    """Chart `observability.otlpProxy`: the kernel's SORTYARD_OTLP_PROXY, and no one else's."""
    docs = render(*kernel_values(tmp_path))
    assert "SORTYARD_OTLP_PROXY" not in env_of(
        containers(component(docs, "Deployment", "kernel"))["kernel"]
    )
    proxy = "http://sortyard-tailnet:1055"
    docs = render(*kernel_values(tmp_path), "--set", f"observability.otlpProxy={proxy}")
    kernel = containers(component(docs, "Deployment", "kernel"))["kernel"]
    assert env_of(kernel)["SORTYARD_OTLP_PROXY"] == {"name": "SORTYARD_OTLP_PROXY", "value": proxy}
    api = containers(component(docs, "Deployment", "api"))["api"]
    assert "SORTYARD_OTLP_PROXY" not in env_of(api)
