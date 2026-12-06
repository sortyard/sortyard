"""Metrics and traces the services export (OBS-010, OBS-012; SY-DEC-036 item 13).

The deployment's observability stack reads two formats, and this module writes both on the
standard library alone:

- **metrics** in the Prometheus text exposition format (version 0.0.4), served at
  `GET /metrics`: by the API on its own port, by the kernel on `SORTYARD_METRICS_PORT`. A scrape
  carries the bearer token in `SORTYARD_METRICS_TOKEN`; with none set, neither serves any (their
  series name projects, and a pod's port is reachable from the cluster network);
- **traces** over OTLP/HTTP (JSON encoding) to `OTEL_EXPORTER_OTLP_ENDPOINT` (or
  `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, the full URL), the OpenTelemetry Collector's own
  receiver, when one is set. Spans wait in a bounded outbox and are sent by one background
  thread; a span that finds the outbox full, a batch the collector refuses, or the spans its
  reply's partial success reports rejected, are dropped and counted
  (`sortyard_telemetry_spans_dropped_total`). Nothing waits on the collector, and no
  redirect is followed: the configured headers go to the endpoint and nowhere else.

The ledger stays the record: these are projections of what the services already record, and
nothing reads them back.
"""

from __future__ import annotations

import collections
import contextlib
import hashlib
import hmac
import http.client
import json
import logging
import math
import os
import socket
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

log = logging.getLogger(__name__)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
#: Seconds: the time-in-state buckets run from a minute to a day, the request buckets from 5 ms.
STATE_BUCKETS = (1.0, 10.0, 60.0, 300.0, 900.0, 1800.0, 3600.0, 7200.0, 21600.0, 86400.0)
REQUEST_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
SPAN_KIND_INTERNAL, SPAN_KIND_SERVER = 1, 2
OUTBOX = 5000  # spans waiting for the collector, at most
# Of which the spans of requests no one was let through for (unauthenticated, refused at the
# door) have a share of their own: anyone can make them, so they evict only each other.
UNVETTED_OUTBOX = 500
BATCH = 256
# Of a collector's reply, at most this much is read (its body says nothing the export needs):
# an oversized reply never fills the process's memory.
REPLY_BYTES = 64 * 1024
# Seconds an export (connect, request, the collector's whole reply) may take, in all.
EXPORT_SECONDS = 30.0


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(names: Sequence[str], values: Sequence[str], extra: str = "") -> str:
    pairs = [f'{name}="{_escape(value)}"' for name, value in zip(names, values, strict=True)]
    if extra:
        pairs.append(extra)
    return "{" + ",".join(pairs) + "}" if pairs else ""


def _number(value: float) -> str:
    if math.isinf(value):
        return "+Inf"
    return repr(int(value)) if float(value).is_integer() else repr(value)


class Counter:
    def __init__(self, name: str, help: str, labels: Sequence[str]) -> None:
        self.name, self.help, self.labels = name, help, tuple(labels)
        self._values: dict[tuple[str, ...], float] = {}
        self._lock = threading.Lock()

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        """The sum over every series whose labels include `labels`."""
        with self._lock:
            items = list(self._values.items())
        return sum(v for key, v in items if _matches(self.labels, key, labels))

    def render(self) -> list[str]:
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} counter"]
        with self._lock:
            items = sorted(self._values.items())
        lines += [f"{self.name}{_labels(self.labels, k)} {_number(v)}" for k, v in items]
        return lines


class Histogram:
    def __init__(
        self, name: str, help: str, labels: Sequence[str], buckets: Sequence[float]
    ) -> None:
        self.name, self.help, self.labels = name, help, tuple(labels)
        self.buckets = (*sorted(buckets), math.inf)
        # Per series: the count in each bucket (not cumulative), the sum.
        self._values: dict[tuple[str, ...], tuple[list[int], list[float]]] = {}
        self._lock = threading.Lock()

    def observe(self, value: float, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.labels)
        at = next(i for i, bound in enumerate(self.buckets) if value <= bound)
        with self._lock:
            counts, total = self._values.setdefault(key, ([0] * len(self.buckets), [0.0]))
            counts[at] += 1
            total[0] += value

    def unobserve(self, value: float, **labels: str) -> None:
        """Take back one `observe(value, **labels)` (of a count whose claim did not commit)."""
        key = tuple(str(labels[name]) for name in self.labels)
        at = next(i for i, bound in enumerate(self.buckets) if value <= bound)
        with self._lock:
            if (found := self._values.get(key)) is not None and found[0][at] > 0:
                found[0][at] -= 1
                found[1][0] -= value

    def count(self, **labels: str) -> int:
        with self._lock:
            items = list(self._values.items())
        return sum(sum(c) for key, (c, _) in items if _matches(self.labels, key, labels))

    def sum(self, **labels: str) -> float:
        with self._lock:
            items = list(self._values.items())
        return sum(s[0] for key, (_, s) in items if _matches(self.labels, key, labels))

    def render(self) -> list[str]:
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} histogram"]
        with self._lock:
            items = sorted((k, (list(c), s[0])) for k, (c, s) in self._values.items())
        for key, (counts, total) in items:
            running = 0
            for bound, count in zip(self.buckets, counts, strict=True):
                running += count
                le = f'le="{_number(bound)}"'
                lines.append(f"{self.name}_bucket{_labels(self.labels, key, le)} {running}")
            lines.append(f"{self.name}_sum{_labels(self.labels, key)} {_number(total)}")
            lines.append(f"{self.name}_count{_labels(self.labels, key)} {running}")
        return lines


def _matches(names: Sequence[str], key: Sequence[str], wanted: Mapping[str, str]) -> bool:
    given = dict(zip(names, key, strict=True))
    return all(given.get(name) == str(value) for name, value in wanted.items())


class Registry:
    """The metrics of one process, rendered together."""

    def __init__(self) -> None:
        self._metrics: dict[str, Counter | Histogram] = {}
        self._lock = threading.Lock()

    def counter(self, name: str, help: str, labels: Sequence[str] = ()) -> Counter:
        with self._lock:
            made = self._metrics.setdefault(name, Counter(name, help, labels))
        assert isinstance(made, Counter) and made.labels == tuple(labels), name
        return made

    def histogram(
        self, name: str, help: str, labels: Sequence[str], buckets: Sequence[float]
    ) -> Histogram:
        with self._lock:
            made = self._metrics.setdefault(name, Histogram(name, help, labels, buckets))
        assert isinstance(made, Histogram) and made.labels == tuple(labels), name
        return made

    def render(self) -> str:
        with self._lock:
            metrics = sorted(self._metrics.items())
        return "".join(line + "\n" for _, metric in metrics for line in metric.render())


def authorized(header: str | None, token: str | None) -> bool:
    """A scrape is answered when no token is configured, or when it carries that token."""
    if not token:
        return True
    return hmac.compare_digest((header or "").encode(), f"Bearer {token}".encode())


# A scrape listener's bounds: connections handled at once (one more is closed unread), and the
# seconds a connection may take, per read or write and in all.
SCRAPE_CONNECTIONS = 4
SCRAPE_TIMEOUT = 5.0
SCRAPE_DEADLINE = 10.0


class _ScrapeServer(ThreadingHTTPServer):
    """A `ThreadingHTTPServer` holding at most `SCRAPE_CONNECTIONS` connections, each closed
    `SCRAPE_DEADLINE` seconds after it was accepted: the listener takes any caller on the
    network, so a caller that opens connections and never finishes them holds a bounded few
    threads, briefly."""

    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._slots = threading.BoundedSemaphore(SCRAPE_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        deadline = threading.Timer(SCRAPE_DEADLINE, _cut, (request,))
        deadline.daemon = True
        deadline.start()
        try:
            super().process_request_thread(request, client_address)
        finally:
            deadline.cancel()
            self._slots.release()


def _cut(request: Any) -> None:
    """End a connection past its deadline: a read or write blocked on it returns at once."""
    with contextlib.suppress(OSError):
        request.shutdown(socket.SHUT_RDWR)


def serve_metrics(
    registry: Registry, host: str, port: int, token: str | None = None
) -> ThreadingHTTPServer:
    """Serve `GET /metrics` on a daemon thread; `shutdown()` the server to stop it.

    Only to a scrape that carries `token`: with none, every request is answered 404."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] != "/metrics" or not token:
                self.send_error(404)
            elif not authorized(self.headers.get("Authorization"), token):
                self.send_error(401)
            else:
                body = registry.render().encode()
                self.send_response(200)
                self.send_header("Content-Type", CONTENT_TYPE)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        # Each read and write of a scrape waits at most this long (a socket timeout).
        timeout = SCRAPE_TIMEOUT

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = _ScrapeServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, name="metrics", daemon=True).start()
    return server


# Traces.


def trace_id(*parts: str) -> str:
    """A W3C trace id (32 hex) fixed by its parts: an item's stays share one trace."""
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:32]


def span_id(*parts: str) -> str:
    return hashlib.sha256(("span\x00" + "\x00".join(parts)).encode()).hexdigest()[:16]


def _nanos(moment: datetime) -> str:
    return str(int(moment.timestamp() * 1_000_000) * 1000)


def _attribute(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    return {"key": key, "value": {"stringValue": str(value)}}


class Tracer:
    """Finished spans of one service, held in a bounded outbox until `flush` sends them.

    Without an endpoint the spans are kept (the newest `OUTBOX`) and never sent, which is how a
    test reads them; with one, a daemon thread flushes every `interval` seconds."""

    def __init__(
        self,
        service: str,
        registry: Registry,
        endpoint: str | None = None,
        *,
        interval: float = 5.0,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.service, self.endpoint = service, endpoint
        self._shown = _shown(endpoint)  # the endpoint as logged: no credential it may carry
        self.headers = dict(headers or {})
        self.outbox: collections.deque[dict[str, Any]] = collections.deque()
        self.unvetted: collections.deque[dict[str, Any]] = collections.deque()
        self._lock = threading.Lock()
        self.dropped = registry.counter(
            "sortyard_telemetry_spans_dropped_total",
            "Spans not delivered to the collector: the outbox was full, it refused them, or its"
            " reply to them was not read whole (unconfirmed).",
            ("service", "why"),
        )
        self.exported = registry.counter(
            "sortyard_telemetry_spans_exported_total",
            "Spans the collector accepted.",
            ("service",),
        )
        if endpoint:
            threading.Thread(target=self._run, args=(interval,), daemon=True).start()

    @classmethod
    def from_env(cls, service: str, registry: Registry, env: Mapping[str, str]) -> Tracer:
        endpoint = env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or None
        if endpoint is None and env.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
            endpoint = env["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/") + "/v1/traces"
        headers = dict(
            pair.split("=", 1)
            for pair in env.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(",")
            if "=" in pair
        )
        return cls(service, registry, endpoint, headers=headers)

    def span(
        self,
        name: str,
        *,
        trace: str,
        span: str,
        start: datetime,
        end: datetime,
        attributes: Mapping[str, Any],
        parent: str | None = None,
        error: bool = False,
        kind: int = SPAN_KIND_INTERNAL,
        links: Sequence[tuple[str, str]] = (),
        vetted: bool = True,
    ) -> dict[str, Any] | None:
        """Queue a finished span. One not `vetted` (of a request anyone could make, let into no
        workspace) is held in a share of its own, where a full share evicts only its own kind:
        a flood of them never pushes out another span. Returns the span a full share evicted,
        if any (for `withdraw` to put back)."""
        record: dict[str, Any] = {
            "traceId": trace,
            "spanId": span,
            "name": name,
            "kind": kind,
            "startTimeUnixNano": _nanos(start),
            "endTimeUnixNano": _nanos(max(start, end)),
            "attributes": [_attribute(k, v) for k, v in attributes.items() if v is not None],
            "status": {"code": 2 if error else 1},
        }
        if parent:
            record["parentSpanId"] = parent
        if links:
            record["links"] = [{"traceId": t, "spanId": s} for t, s in links]
        box, cap = (self.outbox, OUTBOX) if vetted else (self.unvetted, UNVETTED_OUTBOX)
        evicted = None
        with self._lock:
            if len(box) >= cap:
                evicted = box.popleft()
                self.dropped.inc(service=self.service, why="outbox_full")
            box.append(record)
        return evicted

    def withdraw(self, trace: str, span: str, evicted: Mapping[str, Any] | None = None) -> None:
        """Take back a span still waiting in the outbox (of a count whose claim did not
        commit); one already sent stays sent. The span its queueing `evicted` (when given) is
        put back at the head, where it was, and is no longer counted dropped: a withdrawn span
        never costs the outbox a span that stands."""
        with self._lock:
            for record in self.outbox:
                if record["traceId"] == trace and record["spanId"] == span:
                    self.outbox.remove(record)
                    if evicted is not None and len(self.outbox) < OUTBOX:
                        self.outbox.appendleft(dict(evicted))
                        self.dropped.inc(-1.0, service=self.service, why="outbox_full")
                    return

    def spans(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.outbox) + list(self.unvetted)

    def payload(self, spans: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """The OTLP ExportTraceServiceRequest (JSON encoding) of `spans`."""
        resource = {"attributes": [_attribute("service.name", self.service)]}
        scope = {"name": "sortyard", "version": _version()}
        return {
            "resourceSpans": [
                {"resource": resource, "scopeSpans": [{"scope": scope, "spans": list(spans)}]}
            ]
        }

    def flush(self, deadline: float | None = None) -> None:
        """Send what the outbox holds, a batch at a time (until the monotonic `deadline`, when
        given). Raises nothing: a batch that fails is counted dropped, by why."""
        if not self.endpoint:
            return
        while deadline is None or time.monotonic() < deadline:
            with self._lock:
                batch = [self.outbox.popleft() for _ in range(min(BATCH, len(self.outbox)))]
                more = min(BATCH - len(batch), len(self.unvetted))
                batch += [self.unvetted.popleft() for _ in range(more)]
            if not batch:
                return
            self._export(batch)

    def close(self, timeout: float = EXPORT_SECONDS) -> None:
        """Send what is buffered before the process stops (within `timeout` seconds)."""
        self.flush(time.monotonic() + timeout)

    def _export(self, batch: list[dict[str, Any]]) -> None:
        # The request is built inside the handler: an endpoint urllib cannot use (no scheme,
        # say) fails the batch, counted, and stops no exporter.
        try:
            request = urllib.request.Request(
                self.endpoint or "",
                data=json.dumps(self.payload(batch)).encode(),
                method="POST",
                headers={"Content-Type": "application/json", **self.headers},
            )
        except Exception as error:
            log.warning("trace export to %s failed: %s", self._shown, _kind(error))
            self.dropped.inc(len(batch), service=self.service, why="export_failed")
            return
        # The whole export (connect, headers, body) within EXPORT_SECONDS: past it, its socket
        # is shut, so a collector trickling its answer holds the exporter no longer.
        with _Deadline(EXPORT_SECONDS) as deadline:
            try:
                reply = _OPENER.open(request, timeout=10)
            except Exception as error:  # refused or unreachable (OSError, HTTPException, ...)
                log.warning("trace export to %s failed: %s", self._shown, _kind(error))
                self.dropped.inc(len(batch), service=self.service, why="export_failed")
                return
            # Answered 2xx: the collector took the batch, but for the spans its reply's
            # partial success says it rejected (OTLP `partialSuccess.rejectedSpans`), counted
            # dropped. A reply unread whole (cut short, past REPLY_BYTES, or past the deadline)
            # may hold a rejection unseen: its spans are counted unconfirmed, never exported.
            body, whole = b"", False
            try:
                with reply:
                    body = reply.read(REPLY_BYTES)
                    whole = reply.read(1) == b""
            except Exception as error:
                log.debug("trace export reply from %s unread: %s", self._shown, _kind(error))
            whole = whole and not deadline.expired
        if not whole:
            log.warning(
                "trace export to %s: reply unread, %d spans unconfirmed", self._shown, len(batch)
            )
            self.dropped.inc(len(batch), service=self.service, why="unconfirmed")
            return
        count = _rejected(body)
        if count is None:  # no acknowledgement, or a count that is no count: none confirmed
            log.warning(
                "trace export to %s: reply no acknowledgement, %d spans unconfirmed",
                self._shown,
                len(batch),
            )
            self.dropped.inc(len(batch), service=self.service, why="unconfirmed")
            return
        rejected = min(len(batch), count)
        if rejected:
            # Its count only: the collector's message is never logged, since a collector or a
            # gateway may echo what it was sent (an Authorization header) into it.
            log.warning("trace export to %s: %d spans rejected", self._shown, rejected)
            self.dropped.inc(rejected, service=self.service, why="rejected")
        if len(batch) > rejected:
            self.exported.inc(len(batch) - rejected, service=self.service)

    def _run(self, interval: float) -> None:
        event = threading.Event()
        while not event.wait(interval):
            try:
                self.flush()
            except Exception:  # the exporter outlives any one batch
                log.exception("trace export")


def _partial_success(body: bytes) -> Mapping[str, Any] | None:
    """The reply's partial success: {} when it reports none (an empty body, or an
    ExportTraceServiceResponse without one), None when the reply is no acknowledgement (not
    JSON, as an error page a gateway answers 200 with is not; JSON but no object; or a
    `partialSuccess` that is no object): what the collector took is then unknown."""
    if not body.strip():
        return {}
    try:
        reply = json.loads(body)
    except (ValueError, RecursionError):  # malformed, or nested past the parser's depth
        return None
    if not isinstance(reply, dict):
        return None
    partial = reply.get("partialSuccess")
    if partial is None:
        return {}
    return partial if isinstance(partial, dict) else None


def _shown(endpoint: str | None) -> str:
    """An endpoint as logged: its scheme, host and port only. Its user info, its path and its
    query (any of which may carry a collector's token) are never written to a log."""
    try:
        parts = urllib.parse.urlsplit(endpoint or "")
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unparsable endpoint>"
    return f"{parts.scheme}://{host}{port}" if parts.scheme else "<endpoint>"


def _kind(error: BaseException) -> str:
    """An export error as its type only: its text may quote a header value (an invalid one's
    message holds it whole), and the exporter's headers may carry a credential."""
    return type(error).__name__


def _rejected(body: bytes) -> int | None:
    """The spans an OTLP reply's partial success reports rejected (an int64, which the JSON
    encoding may give as a string): 0 when it reports none (an empty body, as a collector's
    empty success is, or a response without one), None when the reply is no acknowledgement
    (`_partial_success`) or gives a count that is no count (a negative, a fraction, a list,
    `1e999`): what it rejected is then unknown."""
    partial = _partial_success(body)
    if partial is None:
        return None
    value = partial.get("rejectedSpans")
    if value is None or value == "":
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None  # a float, a list, an object: no int64 the encoding gives
    try:
        count = int(value.strip() if isinstance(value, str) else value)
    except (ValueError, OverflowError):
        return None
    return count if count >= 0 else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect: a span batch carries the configured OTLP headers (credentials,
    often), and a collector's redirect must not carry them anywhere else. A 3xx is an export
    the collector refused."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# The sockets the current thread's export opened, shut when its deadline passes.
_EXPORTING = threading.local()


class _Deadline:
    """An export's total deadline: when `seconds` pass before it ends, every socket it opened
    is shut down, so a read blocked on it (a trickled header or body) ends at once."""

    def __init__(self, seconds: float) -> None:
        self.seconds, self.expired = seconds, False
        self._sockets: list[socket.socket] = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True

    def add(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.append(sock)
            expired = self.expired
        if expired:
            _shut(sock)

    def _expire(self) -> None:
        with self._lock:
            self.expired = True
            sockets = list(self._sockets)
        for sock in sockets:
            _shut(sock)

    def __enter__(self) -> _Deadline:
        _EXPORTING.deadline = self
        self._timer.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._timer.cancel()
        _EXPORTING.deadline = None


def _shut(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _watched(base: type[http.client.HTTPConnection]) -> type[http.client.HTTPConnection]:
    class Watched(base):  # type: ignore[valid-type,misc]
        def connect(self) -> None:
            super().connect()
            deadline = getattr(_EXPORTING, "deadline", None)
            if deadline is not None and self.sock is not None:
                deadline.add(self.sock)

    return Watched


_HTTP, _HTTPS = _watched(http.client.HTTPConnection), _watched(http.client.HTTPSConnection)


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTP, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTPS, req, context=self._context)  # type: ignore[attr-defined]


# The OTLP sender: urllib's handlers with redirects refused, its sockets under the deadline.
_OPENER = urllib.request.build_opener(_NoRedirect, _HTTPHandler, _HTTPSHandler)


def _version() -> str:
    from sortyard import __version__

    return __version__


def metrics_token(env: Mapping[str, str] = os.environ) -> str | None:
    return env.get("SORTYARD_METRICS_TOKEN") or None
