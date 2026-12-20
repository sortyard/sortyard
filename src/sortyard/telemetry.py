"""Traces the kernel exports to SigNoz, or any OTLP/HTTP collector (owner intent I123, the traces
addendum).

One trace per item, its id fixed by the workspace and the item (`trace_id`: the first 16 bytes
of a SHA-256), and every span id fixed by what it stands for (`span_id`: the item and a stay's
sequence, or a Job's dispatch). Nothing about a trace is held in memory: each span is built and
queued once, when what it stands for has ended, by whoever sees that end (the kernel's record
step, `sortyard.lane.traces`). getItem shows the same id (`item_trace_id`) and a worker Job prints
it in its log, from its brief.

Spans go out over OTLP/HTTP in its JSON encoding, on the standard library alone, to
`OTEL_EXPORTER_OTLP_ENDPOINT` + `/v1/traces` (or `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, the full
URL; `OTEL_EXPORTER_OTLP_HEADERS` adds headers, `k=v,k=v`; `SORTYARD_OTLP_PROXY` names an HTTP
proxy the exports alone go through, such as the install's tailnet node, when the collector is
reached only over the tailnet). Unset, no span is built at all. A
queued span waits in a bounded outbox (`OUTBOX`; full, the oldest is dropped and counted) and one
daemon thread sends it in batches: nothing the kernel does waits on the collector, a failed
export is logged by its kind and its endpoint's host only (a header or a URL may carry a
credential), and no redirect is followed. Retries are bounded (lead, 2026-12-20: an exporter that
retried an unreachable collector forever kept a process from exiting): a batch the collector has
not taken after `RETRIES` sends in a row is dropped and the count logged, and when the process
exits, or `close` is called, the sender stops within `SHUTDOWN` seconds, dropping what it could
not send and logging how many spans or points that was. The prior work of #180 is where the sender
comes from.

Metrics (SY-DEC-036 item 13) go the same way beside them, from a `Meter`: OTLP/HTTP JSON to
`OTEL_EXPORTER_OTLP_ENDPOINT` + `/v1/metrics` (or `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, the full
URL), with the same headers, proxy, outbox, requeue and attribute rule, in delta temporality.
Unset, no metric is built. Each point is recorded once the part of a trace it counts has ended,
marked counted apart from the spans sent (`sortyard.lane.traces`), so a stay, a Job or an item
is counted once; its delta window is the meter's own (`Meter`), so a stream's windows never
overlap. A header that describes the body (`Content-Type` and the like) is never taken from
`OTEL_EXPORTER_OTLP_HEADERS`: the body is JSON and says so.

An attribute holds a name, a number or a flag only (`attribute`): a string that is not a short
name, or that the one redaction (`sortyard.redaction.masked`) would mask, is left out of the span.
Log text, prompts, findings, answers and tokens therefore cannot reach a collector by mistake.

The ids and the worker's `stats` contract (`STATS`, `clean_stats`) are in
`sortyard.kernel.trace_ids`, which the kernel reads; they are named here too.
"""

from __future__ import annotations

import atexit
import collections
import json
import logging
import math
import threading
import time
import urllib.parse
import urllib.request
import weakref
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sortyard.kernel.trace_ids import STAT_MAX, STATS, clean_stats, span_id, trace_id
from sortyard.redaction import masked

log = logging.getLogger("sortyard.telemetry")
__all__ = [
    "STATS",
    "STAT_MAX",
    "Meter",
    "Tracer",
    "clean_stats",
    "item_trace_id",
    "span_id",
    "trace_id",
]
item_trace_id = trace_id  # what getItem shows

TRACES_PATH = "/v1/traces"
METRICS_PATH = "/v1/metrics"
TEMPORALITY_DELTA = 1  # AggregationTemporality AGGREGATION_TEMPORALITY_DELTA
SPAN_KIND_INTERNAL = 1
STATUS_OK, STATUS_ERROR = 1, 2
OUTBOX = 4096  # spans waiting for the collector, at most
BATCH = 256
REPLY_BYTES = 64 * 1024  # of a collector's reply, at most this much is read
TIMEOUT = 10.0  # seconds, per connect, read or write of one export
INTERVAL = 5.0  # seconds between two sends of what the outbox holds
RETRIES = 3  # sends in a row a batch is given before it is dropped
SHUTDOWN = 3.0  # seconds, at most, a sender takes to stop at exit or `close`
INT64_MAX = 2**63 - 1  # an OTLP int (an attribute's intValue, a sum's asInt) is an int64
FIXED64_MAX = 2**64 - 1  # a time is a fixed64 of nanoseconds since the epoch

# A string attribute is a name: a state, an outcome, a model, an id.
_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789@_.:/+-")
NAME_LIMIT = 128


def is_name(value: str) -> bool:
    """A short name (no spaces, no prose) that the one redaction leaves as it is."""
    return (
        0 < len(value) <= NAME_LIMIT
        and set(value) <= _NAME_CHARS
        and masked(value) == value
        and masked(f"x {value}") == f"x {value}"
    )


def attribute(key: str, value: Any) -> dict[str, Any] | None:
    """An OTLP KeyValue of a name, a whole number, a finite number or a flag; None for anything
    else, which is then left out of the span."""
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        if not -INT64_MAX - 1 <= value <= INT64_MAX:
            return None  # not an int64: the collector would refuse the whole batch
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float) and math.isfinite(value):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, str) and is_name(value):
        return {"key": key, "value": {"stringValue": value}}
    return None


def _nanos(moment: datetime) -> str:
    return _wire_time(int(moment.timestamp() * 1_000_000) * 1000)


def _wire_time(nanos: int) -> str:
    """A time as its fixed64 says it: nanoseconds since the epoch, within the field's range."""
    return str(min(max(0, nanos), FIXED64_MAX))


INVALID_ENDPOINT = "<invalid endpoint>"
"""What names a URL setting that does not parse or validate, in every message and label: no
piece of its text is shown, since which piece is the authority's user information is exactly
what a malformed URL leaves undecided."""


def _shown(endpoint: str) -> str:
    """An endpoint as logged: built only from its parsed scheme, host name and port, never from
    its raw authority text; one that does not parse or validate is `INVALID_ENDPOINT`."""
    try:
        parts = urllib.parse.urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return INVALID_ENDPOINT
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host or not _plain_host(host):
        return INVALID_ENDPOINT
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


def _plain_host(host: str) -> bool:
    """Whether a parsed host name is plainly one: printable ASCII with no space, user
    information separator or path character in it."""
    return all(c.isascii() and c.isprintable() and c not in " @/\\?#%" for c in host)


def _split(url: str, setting: str) -> urllib.parse.SplitResult:
    """`url` (the value of `setting`) parsed, port included; a URL that does not parse raises
    a ValueError naming only the setting and `INVALID_ENDPOINT`: urllib's own error quotes the
    whole authority, password and all, and it is not chained."""
    try:
        parts = urllib.parse.urlsplit(url)
        parts.port  # noqa: B018 - parsed here so that a bad port fails here too
    except ValueError:
        raise ValueError(f"{setting} is not a URL: {INVALID_ENDPOINT}") from None
    return parts


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect: the configured headers go to the endpoint and nowhere else."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _signal_url(base: str, path: str) -> str:
    """The base endpoint with a signal's path appended to its path: a query or a fragment the
    base carries stays the URL's query, and the path still names the signal."""
    parts = _split(base, "OTEL_EXPORTER_OTLP_ENDPOINT")
    return urllib.parse.urlunsplit(parts._replace(path=parts.path.rstrip("/") + path))


def _endpoint(env: Mapping[str, str], full: str, path: str) -> str | None:
    """The signal's URL, or None; ValueError (naming no credential) when it does not parse."""
    if url := env.get(full, "").strip():
        _split(url, full)
        return url
    if base := env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return _signal_url(base, path)
    return None


def endpoint_of(env: Mapping[str, str]) -> str | None:
    """The traces URL the environment names, or None: tracing is off."""
    return _endpoint(env, "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", TRACES_PATH)


def metrics_endpoint_of(env: Mapping[str, str]) -> str | None:
    """The metrics URL the environment names, or None: no metric is built."""
    return _endpoint(env, "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", METRICS_PATH)


def proxy_of(env: Mapping[str, str]) -> str | None:
    """The HTTP proxy the exports go through (`SORTYARD_OTLP_PROXY`), or None: sent directly."""
    return env.get("SORTYARD_OTLP_PROXY", "").strip() or None


def _opener(proxy: str | None) -> urllib.request.OpenerDirector:
    """The exports' opener: no redirect followed. With a proxy, the process's own proxy
    settings (HTTP(S)_PROXY, NO_PROXY) are not read: each request is pointed at the proxy
    itself (`_through`), so none can go around it."""
    if proxy is None:
        return _OPENER
    return urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def proxy_host(proxy: str | None) -> str | None:
    """The host:port of an http:// proxy URL; ValueError for any other."""
    if proxy is None:
        return None
    parts = _split(proxy, "SORTYARD_OTLP_PROXY")
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        raise ValueError("SORTYARD_OTLP_PROXY is an http://host:port proxy, with no credential")
    return f"{parts.hostname}:{parts.port or 80}"


def headers_of(env: Mapping[str, str]) -> dict[str, str]:
    pairs = env.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(",")
    return {
        urllib.parse.unquote(k).strip(): urllib.parse.unquote(v).strip()
        for k, _, v in (pair.partition("=") for pair in pairs if "=" in pair)
    }


# Headers that describe the body or how it is carried: the sender sets them for what it sends
# (JSON, its length), so a configured one is not sent (it would mislabel the body).
_BODY_HEADERS = frozenset(
    {"content-type", "content-length", "content-encoding", "transfer-encoding"}
)


class _Sender:
    """Records of one service, queued here and sent in batches by a daemon thread to
    `endpoint` (`PATH` of the signal): the outbox, the batch requeue, the proxy and the
    no-redirect opener a `Tracer` and a `Meter` share."""

    KIND = "trace"  # as logged
    UNIT = "spans"
    REJECTED = "rejectedSpans"  # the partial success's count of what was refused

    def __init__(
        self,
        service: str,
        endpoint: str,
        *,
        headers: Mapping[str, str] | None = None,
        interval: float = INTERVAL,
        outbox: int = OUTBOX,
        proxy: str | None = None,
    ) -> None:
        self.service, self.endpoint = service, endpoint
        self._opener, self._proxy = _opener(proxy), proxy_host(proxy)
        self._shown = _shown(endpoint)
        self._headers = {
            k: v for k, v in (headers or {}).items() if k.strip().lower() not in _BODY_HEADERS
        }
        self._outbox: collections.deque[dict[str, Any]] = collections.deque(maxlen=outbox)
        self._lock, self._sending = threading.Lock(), threading.Lock()
        self._wake, self._interval = threading.Event(), interval
        self._closed = threading.Event()
        self._failures = 0  # sends in a row the front batch has failed
        self._pending = 0  # records taken from the outbox for a send that has not ended
        self.exported = self.dropped = self.failed = 0
        _LIVE.add(self)
        threading.Thread(target=self._run, name=f"{self.KIND}-export", daemon=True).start()

    def _queue(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._queue_locked(record)

    def _queue_locked(self, record: dict[str, Any]) -> None:
        """Queue `record` for the next send. The caller holds `_lock`. Once the sender is
        closed nothing is sent again: a record that arrives then (a trace pass that was under
        way in a thread when the process shut down) is dropped, counted and said, never left
        queued where nothing would send or count it."""
        if self._closed.is_set():
            self.dropped += 1
            log.warning(
                "%s export to %s closed: 1 %s arrived after it stopped, dropped",
                self.KIND,
                self._shown,
                self.UNIT,
            )
            return
        if len(self._outbox) == self._outbox.maxlen:
            self.dropped += 1  # the oldest goes
        self._outbox.append(record)

    def payload(self, records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        raise NotImplementedError

    def flush(self, timeout: float = TIMEOUT) -> None:
        """Send everything queued so far, a batch at a time; raises nothing. A batch the
        collector did not take (refused, unreachable) goes back to the front of the outbox and
        this flush stops: the next one, an interval later, sends it again. An item's spans are
        queued once (`sortyard.trace_sent`), so a send that failed once must not lose them (seen
        on pegasus 12-08: no item's trace reached SigNoz between 13:19Z and 14:46Z). Spans are
        dropped when the outbox is full (the oldest go), and when a batch has failed `RETRIES`
        sends in a row (the collector is gone; retrying it forever would keep the process
        alive), each drop counted and logged. Once the sender is closed, nothing more is sent."""
        with self._sending:
            while not self._closed.is_set():
                with self._lock:
                    batch = [self._outbox.popleft() for _ in range(min(BATCH, len(self._outbox)))]
                    self._pending = len(batch)  # out of the outbox, not yet sent
                if not batch:
                    return
                sent = self._export(batch, timeout)
                with self._lock:
                    if self._closed.is_set():
                        return  # `close` counted the batch dropped, and said so
                    self._pending = 0
                    if sent:
                        self._failures = 0
                        continue
                    self._failures += 1
                    retried = self._failures < RETRIES
                    if retried:
                        self._requeue_locked(batch)
                    else:
                        self._failures = 0
                        self.dropped += len(batch)
                if not retried:
                    log.warning(
                        "%s export to %s failed %d times in a row: %d %s dropped",
                        self.KIND,
                        self._shown,
                        RETRIES,
                        len(batch),
                        self.UNIT,
                    )
                return

    def _requeue_locked(self, batch: list[dict[str, Any]]) -> None:
        """Put a batch that was not sent back in front of what was queued since, oldest first;
        what no longer fits is dropped from the oldest end. The caller holds `_lock`."""
        kept = [*batch, *self._outbox]
        room = self._outbox.maxlen or len(kept)
        lost = max(0, len(kept) - room)
        self.dropped += lost
        self._outbox.clear()
        self._outbox.extend(kept[lost:])

    def close(self, timeout: float = SHUTDOWN) -> int:
        """Send what is queued before the process stops, for at most `timeout` seconds, then
        stop: what was not sent by then (still queued, or in a send that has not answered) is
        dropped and its count logged. Returns that count; a second close does nothing. Called
        at process exit for every sender not closed before (`_close_all`)."""
        if self._closed.is_set():
            return 0
        deadline = time.monotonic() + max(0.0, timeout)

        def last() -> None:
            # The send already under way (the daemon's) ends first: within the time left,
            # one more pass with each export's timeout cut to what remains.
            if self._sending.acquire(timeout=max(0.0, deadline - time.monotonic())):
                self._sending.release()
                left = deadline - time.monotonic()
                if left > 0:
                    self.flush(timeout=left)

        done = threading.Thread(target=last, name=f"{self.KIND}-close", daemon=True)
        done.start()
        done.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            self._closed.set()
            self._wake.set()
            lost = len(self._outbox) + self._pending
            self._outbox.clear()
            self._pending = 0
            self.dropped += lost
        _LIVE.discard(self)
        if lost:
            log.warning(
                "%s export to %s stopped: %d %s not sent, dropped",
                self.KIND,
                self._shown,
                lost,
                self.UNIT,
            )
        return lost

    def request(self, batch: list[dict[str, Any]]) -> urllib.request.Request:
        """The export of `batch`, pointed at the proxy when there is one. Its Host header is
        the collector's, set before the request is pointed at the proxy: urllib takes Host
        from the request's host, which `set_proxy` turns into the proxy's (seen on pegasus
        12-08: the tailnet's gateway answered 404 to Host sortyard-tailnet:1055)."""
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(self.payload(batch)).encode(),
            method="POST",
            headers={"Content-Type": "application/json", **self._headers},
        )
        if self._proxy is not None:  # through the proxy: CONNECT for https, else via it
            for name in [k for k in request.headers if k.lower() == "host"]:
                request.remove_header(name)  # a configured Host would win over this one
            request.add_unredirected_header("Host", request.host)
            request.set_proxy(self._proxy, "http")
        return request

    def _export(self, batch: list[dict[str, Any]], timeout: float = TIMEOUT) -> bool:
        """Send one batch; False when the collector did not take it (to be sent again)."""
        try:
            request = self.request(batch)
            with self._opener.open(request, timeout=timeout) as reply:
                body = reply.read(REPLY_BYTES)
        except Exception as failure:  # refused, unreachable, a redirect, a bad endpoint
            if self._closed.is_set():
                return False  # `close` has counted it dropped, and said so
            log.warning(
                "%s export to %s failed (%s): %d %s kept to send again",
                self.KIND,
                self._shown,
                type(failure).__name__,
                len(batch),
                self.UNIT,
            )
            self.failed += 1
            return False
        rejected = _rejected(body, self.REJECTED)
        if rejected:
            log.warning(
                "%s export to %s: %d %s rejected", self.KIND, self._shown, rejected, self.UNIT
            )
        self.dropped += min(rejected, len(batch))
        self.exported += len(batch) - min(rejected, len(batch))
        return True

    def _run(self) -> None:
        while not self._closed.is_set():
            self._wake.wait(self._interval)
            self._wake.clear()
            self.flush()


_LIVE: weakref.WeakSet[_Sender] = weakref.WeakSet()


@atexit.register
def _close_all() -> None:
    """At process exit, every sender not yet closed stops within `SHUTDOWN` seconds (all of
    them together), dropping what it could not send and logging how much that was."""
    senders = list(_LIVE)
    closing = [
        threading.Thread(target=sender.close, name=f"{sender.KIND}-exit", daemon=True)
        for sender in senders
    ]
    for thread in closing:
        thread.start()
    for thread in closing:
        thread.join(SHUTDOWN + 1.0)


class Tracer(_Sender):
    """Finished spans of one service, queued here and sent by a daemon thread to `endpoint`."""

    @classmethod
    def from_env(cls, service: str, env: Mapping[str, str]) -> Tracer | None:
        """The service's tracer when the environment names a collector, else None."""
        endpoint = endpoint_of(env)
        if endpoint is None:
            return None
        return cls(service, endpoint, headers=headers_of(env), proxy=proxy_of(env))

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
    ) -> None:
        """Queue one finished span; never raises, never waits."""
        try:
            kept = [kv for k, v in attributes.items() if (kv := attribute(k, v)) is not None]
            record: dict[str, Any] = {
                "traceId": trace,
                "spanId": span,
                "name": name,
                "kind": SPAN_KIND_INTERNAL,
                "startTimeUnixNano": _nanos(start),
                "endTimeUnixNano": _nanos(max(start, end)),
                "attributes": kept,
                "status": {"code": STATUS_ERROR if error else STATUS_OK},
            }
            if parent:
                record["parentSpanId"] = parent
            self._queue(record)
        except Exception as failure:  # a span is never worth the kernel's step
            log.warning("span %s not queued: %s", name, type(failure).__name__)

    def payload(self, spans: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """The ExportTraceServiceRequest (OTLP JSON encoding) of `spans`."""
        from sortyard import __version__

        resource = {"attributes": [attribute("service.name", self.service)]}
        scope = {"name": "sortyard", "version": __version__}
        return {
            "resourceSpans": [
                {"resource": resource, "scopeSpans": [{"scope": scope, "spans": list(spans)}]}
            ]
        }


class Meter(_Sender):
    """Metric points of one service (OTLP metrics, delta temporality), queued here and sent by
    a daemon thread to `endpoint`. Each point is one recorded value: a histogram point of one
    observation, or a sum point of what was added. The caller records each thing it counts
    once (`sortyard.lane.traces`, where each part of a trace is marked sent), so delta points
    never count it twice. Its attributes follow `attribute` as a span's do.

    A point's window is the meter's, not what it counts: a stream (a name and its attributes)
    starts when the meter does, and each of its points starts where its last one ended and ends
    when it is recorded (later by a nanosecond at least). A stream's windows therefore follow
    each other without overlap whatever the order things are counted in (two Jobs that ran at
    the same time, a stay counted after a longer one), as a collector's delta-to-cumulative
    step requires; the outbox keeps them in that order."""

    KIND = "metric"
    UNIT = "points"
    REJECTED = "rejectedDataPoints"

    def __init__(self, service: str, endpoint: str, **settings: Any) -> None:
        self._started = time.time_ns()
        self._ends: dict[tuple[str, str], int] = {}  # stream -> where its last window ended
        super().__init__(service, endpoint, **settings)

    @classmethod
    def from_env(cls, service: str, env: Mapping[str, str]) -> Meter | None:
        """The service's meter when the environment names a metrics collector, else None."""
        endpoint = metrics_endpoint_of(env)
        if endpoint is None:
            return None
        return cls(service, endpoint, headers=headers_of(env), proxy=proxy_of(env))

    def histogram(
        self, name: str, value: float, *, unit: str, attributes: Mapping[str, Any]
    ) -> None:
        """Queue one observation of `value` as its own histogram point; never raises."""
        self._point(name, "histogram", value, unit, attributes)

    def add(self, name: str, value: int, *, unit: str, attributes: Mapping[str, Any]) -> None:
        """Queue `value` added to the monotonic sum `name`; never raises."""
        self._point(name, "sum", value, unit, attributes)

    def _point(
        self, name: str, kind: str, value: float, unit: str, attributes: Mapping[str, Any]
    ) -> None:
        try:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise TypeError("a point's value is a number")
            if not math.isfinite(value) or (kind == "sum" and value < 0):
                raise ValueError("a point's value is finite, and a sum's not negative")
            if kind == "sum" and isinstance(value, int) and value > INT64_MAX:
                raise ValueError("a sum's whole value is an int64")
            kept = [kv for k, v in attributes.items() if (kv := attribute(k, v)) is not None]
            point: dict[str, Any] = {"attributes": kept}
            if kind == "histogram":
                point.update(count="1", sum=float(value), bucketCounts=["1"])
            elif isinstance(value, int):
                point["asInt"] = str(value)
            else:
                point["asDouble"] = float(value)
            # One stream is a name and its attribute pairs whatever order they come in: its
            # key is the pairs sorted by key, so the same pairs share one run of windows.
            pairs = sorted((kv["key"], json.dumps(kv["value"], sort_keys=True)) for kv in kept)
            stream = (name, json.dumps(pairs))
            with self._lock:  # the window and the queue together: the outbox keeps their order
                start = self._ends.get(stream, self._started)
                end = max(time.time_ns(), start + 1)
                self._ends[stream] = end
                point.update(startTimeUnixNano=_wire_time(start), timeUnixNano=_wire_time(end))
                self._queue_locked({"name": name, "kind": kind, "unit": unit, "point": point})
        except Exception as failure:  # a point is never worth the kernel's step
            log.warning("metric %s not queued: %s", name, type(failure).__name__)

    def payload(self, points: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """The ExportMetricsServiceRequest (OTLP JSON encoding) of `points`: one Metric per
        name, its points in the order they were queued."""
        from sortyard import __version__

        metrics: dict[str, dict[str, Any]] = {}
        for each in points:
            name, kind = each["name"], each["kind"]
            if name not in metrics:
                data: dict[str, Any] = {
                    "dataPoints": [],
                    "aggregationTemporality": TEMPORALITY_DELTA,
                }
                if kind == "sum":
                    data["isMonotonic"] = True
                metrics[name] = {"name": name, "unit": each["unit"], kind: data}
            metrics[name][kind]["dataPoints"].append(each["point"])
        resource = {"attributes": [attribute("service.name", self.service)]}
        scope = {"name": "sortyard", "version": __version__}
        return {
            "resourceMetrics": [
                {
                    "resource": resource,
                    "scopeMetrics": [{"scope": scope, "metrics": list(metrics.values())}],
                }
            ]
        }


def _rejected(body: bytes, key: str = "rejectedSpans") -> int:
    """What an Export*ServiceResponse's partial success says was rejected (`key`: its spans or
    its data points; 0 when it says none, or the body is empty or not one)."""
    try:
        said = json.loads(body) if body.strip() else {}
        value = said.get("partialSuccess", {}).get(key, 0)
        return max(0, int(value))
    except (ValueError, AttributeError, TypeError):
        return 0
