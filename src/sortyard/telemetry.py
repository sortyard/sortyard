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
credential) and dropped, and no redirect is followed. The prior work of #180 is where the sender
comes from.

Metrics (SY-DEC-036 item 13) go the same way beside them, from a `Meter`: OTLP/HTTP JSON to
`OTEL_EXPORTER_OTLP_ENDPOINT` + `/v1/metrics` (or `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, the full
URL), with the same headers, proxy, outbox, requeue and attribute rule, in delta temporality.
Unset, no metric is built. Each point is recorded where the part of a trace it counts is marked
sent (`sortyard.lane.traces`), so a stay, a Job or an item is counted once.

An attribute holds a name, a number or a flag only (`attribute`): a string that is not a short
name, or that the one redaction (`sortyard.redaction.masked`) would mask, is left out of the span.
Log text, prompts, findings, answers and tokens therefore cannot reach a collector by mistake.

The ids and the worker's `stats` contract (`STATS`, `clean_stats`) are in
`sortyard.kernel.trace_ids`, which the kernel reads; they are named here too.
"""

from __future__ import annotations

import collections
import json
import logging
import math
import threading
import urllib.parse
import urllib.request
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
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float) and math.isfinite(value):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, str) and is_name(value):
        return {"key": key, "value": {"stringValue": value}}
    return None


def _nanos(moment: datetime) -> str:
    return str(int(moment.timestamp() * 1_000_000) * 1000)


def _shown(endpoint: str) -> str:
    """An endpoint as logged: its scheme, host and port only."""
    try:
        parts = urllib.parse.urlsplit(endpoint)
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{parts.hostname or ''}{port}"
    except ValueError:
        return "<endpoint>"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect: the configured headers go to the endpoint and nowhere else."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def endpoint_of(env: Mapping[str, str]) -> str | None:
    """The traces URL the environment names, or None: tracing is off."""
    if full := env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip():
        return full
    if base := env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return base.rstrip("/") + TRACES_PATH
    return None


def metrics_endpoint_of(env: Mapping[str, str]) -> str | None:
    """The metrics URL the environment names, or None: no metric is built."""
    if full := env.get("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "").strip():
        return full
    if base := env.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return base.rstrip("/") + METRICS_PATH
    return None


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
    parts = urllib.parse.urlsplit(proxy)
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        raise ValueError("SORTYARD_OTLP_PROXY is an http://host:port proxy, with no credential")
    return f"{parts.hostname}:{parts.port or 80}"


def headers_of(env: Mapping[str, str]) -> dict[str, str]:
    pairs = env.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(",")
    return {
        urllib.parse.unquote(k).strip(): urllib.parse.unquote(v).strip()
        for k, _, v in (pair.partition("=") for pair in pairs if "=" in pair)
    }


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
        self._shown, self._headers = _shown(endpoint), dict(headers or {})
        self._outbox: collections.deque[dict[str, Any]] = collections.deque(maxlen=outbox)
        self._lock, self._sending = threading.Lock(), threading.Lock()
        self._wake, self._interval = threading.Event(), interval
        self.exported = self.dropped = self.failed = 0
        threading.Thread(target=self._run, name=f"{self.KIND}-export", daemon=True).start()

    def _queue(self, record: dict[str, Any]) -> None:
        with self._lock:
            if len(self._outbox) == self._outbox.maxlen:
                self.dropped += 1  # the oldest goes
            self._outbox.append(record)

    def payload(self, records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        raise NotImplementedError

    def flush(self) -> None:
        """Send everything queued so far, a batch at a time; raises nothing. A batch the
        collector did not take (refused, unreachable) goes back to the front of the outbox and
        this flush stops: the next one, an interval later, sends it again. An item's spans are
        queued once (`sortyard.trace_sent`), so a send that failed once must not lose them (seen
        on pegasus 12-08: no item's trace reached SigNoz between 13:19Z and 14:46Z). Spans are
        dropped only when the outbox is full: the oldest go."""
        with self._sending:
            while True:
                with self._lock:
                    batch = [self._outbox.popleft() for _ in range(min(BATCH, len(self._outbox)))]
                if not batch:
                    return
                if not self._export(batch):
                    self._requeue(batch)
                    return

    def _requeue(self, batch: list[dict[str, Any]]) -> None:
        """Put a batch that was not sent back in front of what was queued since, oldest first;
        what no longer fits is dropped from the oldest end."""
        with self._lock:
            kept = [*batch, *self._outbox]
            room = self._outbox.maxlen or len(kept)
            lost = max(0, len(kept) - room)
            self.dropped += lost
            self._outbox.clear()
            self._outbox.extend(kept[lost:])

    def close(self, timeout: float = 30.0) -> None:
        """Send what is queued before the process stops, for at most `timeout` seconds."""
        done = threading.Thread(target=self.flush, name=f"{self.KIND}-close", daemon=True)
        done.start()
        done.join(timeout)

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

    def _export(self, batch: list[dict[str, Any]]) -> bool:
        """Send one batch; False when the collector did not take it (to be sent again)."""
        try:
            request = self.request(batch)
            with self._opener.open(request, timeout=TIMEOUT) as reply:
                body = reply.read(REPLY_BYTES)
        except Exception as failure:  # refused, unreachable, a redirect, a bad endpoint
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
        while True:
            self._wake.wait(self._interval)
            self._wake.clear()
            self.flush()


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
    observation, or a sum point of what was added, over [start, end]. The caller records each
    thing it counts once (`sortyard.lane.traces`, where each part of a trace is marked sent),
    so delta points never count it twice. Its attributes follow `attribute` as a span's do."""

    KIND = "metric"
    UNIT = "points"
    REJECTED = "rejectedDataPoints"

    @classmethod
    def from_env(cls, service: str, env: Mapping[str, str]) -> Meter | None:
        """The service's meter when the environment names a metrics collector, else None."""
        endpoint = metrics_endpoint_of(env)
        if endpoint is None:
            return None
        return cls(service, endpoint, headers=headers_of(env), proxy=proxy_of(env))

    def histogram(
        self,
        name: str,
        value: float,
        *,
        unit: str,
        start: datetime,
        end: datetime,
        attributes: Mapping[str, Any],
    ) -> None:
        """Queue one observation of `value` as its own histogram point; never raises."""
        self._point(name, "histogram", value, unit, start, end, attributes)

    def add(
        self,
        name: str,
        value: int,
        *,
        unit: str,
        start: datetime,
        end: datetime,
        attributes: Mapping[str, Any],
    ) -> None:
        """Queue `value` added to the monotonic sum `name` over [start, end]; never raises."""
        self._point(name, "sum", value, unit, start, end, attributes)

    def _point(
        self,
        name: str,
        kind: str,
        value: float,
        unit: str,
        start: datetime,
        end: datetime,
        attributes: Mapping[str, Any],
    ) -> None:
        try:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise TypeError("a point's value is a number")
            if not math.isfinite(value) or (kind == "sum" and value < 0):
                raise ValueError("a point's value is finite, and a sum's not negative")
            kept = [kv for k, v in attributes.items() if (kv := attribute(k, v)) is not None]
            point: dict[str, Any] = {
                "attributes": kept,
                "startTimeUnixNano": _nanos(start),
                "timeUnixNano": _nanos(max(start, end)),
            }
            if kind == "histogram":
                point.update(count="1", sum=float(value), bucketCounts=["1"])
            elif isinstance(value, int):
                point["asInt"] = str(value)
            else:
                point["asDouble"] = float(value)
            self._queue({"name": name, "kind": kind, "unit": unit, "point": point})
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
