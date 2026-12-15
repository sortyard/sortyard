"""A fake OTLP/HTTP trace collector (SigNoz's ingest), held to the vendored OTLP definitions.

`FakeCollector` serves, over real HTTP in this process, the operations the kernel's exporters
use: `POST /v1/traces` with an `ExportTraceServiceRequest`, and `POST /v1/metrics` with an
`ExportMetricsServiceRequest`, in OTLP's JSON encoding. Nothing in
it is written by hand from memory: the message shapes are read from the opentelemetry-proto
`.proto` files vendored in `tests/contracts/otlp/` (see the README there), and a request body is
checked against them with OTLP's JSON rules (OTLP specification, "JSON Protobuf Encoding"):

- field names are the proto names in lowerCamelCase; any other key is a violation;
- `traceId`, `spanId` and `parentSpanId` are hex (32, 16 and 16 digits; a parent may be
  empty), not base64; any other bytes field is base64;
- enums are integers, and one the proto declares; 64-bit integers are a number or a decimal
  string, 32-bit ones a number; a `oneof` has at most one member set; null is not a value.

A request that breaks a rule, or comes to another path, method or media type, is refused (400,
404, 405, 415) and kept in `violations`. One that passes is answered as a collector does, 200
with an empty `ExportTraceServiceResponse`, and its spans are kept (`spans`, each with its
resource's and its scope's attributes), and its metric points (`points`, each with its
metric's name, type and resource), as are the raw bodies (`bodies`), so a test can look for
text that must never be sent. `refuse` makes it answer 503 for a while, as a collector that is
down does.
"""

from __future__ import annotations

import base64
import binascii
import json
import pathlib
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PROTO_ROOT = pathlib.Path(__file__).parent / "contracts" / "otlp"
REQUEST = "opentelemetry.proto.collector.trace.v1.ExportTraceServiceRequest"
PATH = "/v1/traces"
METRICS_REQUEST = "opentelemetry.proto.collector.metrics.v1.ExportMetricsServiceRequest"
METRICS_PATH = "/v1/metrics"
REQUESTS = {PATH: REQUEST, METRICS_PATH: METRICS_REQUEST}  # the services it serves, by path
_TOKEN = re.compile(r"\s*(?:([A-Za-z_][\w.]*)|(0x[0-9A-Fa-f]+|-?\d+)|(\"[^\"]*\")|(\S))")
_INT32 = {"int32", "uint32", "sint32", "fixed32", "sfixed32"}
_INT64 = {"int64", "uint64", "sint64", "fixed64", "sfixed64"}
_SCALARS = {"string", "bool", "bytes", "double", "float", *_INT32, *_INT64}
_HEX_IDS = {"trace_id": 32, "span_id": 16, "parent_span_id": 16}


@dataclass
class Field:
    name: str
    type: str
    repeated: bool
    oneof: str | None = None

    @property
    def json_name(self) -> str:
        head, *rest = self.name.split("_")
        return head + "".join(part[:1].upper() + part[1:] for part in rest)


@dataclass
class Message:
    name: str
    fields: dict[str, Field] = field(default_factory=dict)  # by JSON name


def _tokens(text: str) -> list[str]:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"//[^\n]*", " ", text)
    return [next(g for g in m.groups() if g is not None) for m in _TOKEN.finditer(text.strip())]


class Protos:
    """The messages and enums of the vendored .proto files, by full name."""

    def __init__(self, root: pathlib.Path = PROTO_ROOT) -> None:
        self.messages: dict[str, Message] = {}
        self.enums: dict[str, set[int]] = {}
        self._scopes: dict[str, str] = {}  # a message's full name -> its package
        for path in sorted(root.rglob("*.proto")):
            self._file(_tokens(path.read_text()))
        for message in self.messages.values():  # every field type resolved to a full name
            for each in message.fields.values():
                each.type = self._resolve(each.type, message.name)

    def _file(self, tokens: list[str]) -> None:
        package, at = "", 0
        while at < len(tokens):
            word = tokens[at]
            if word == "package":
                package, at = tokens[at + 1], at + 3
            elif word in ("syntax", "import", "option"):
                at = tokens.index(";", at) + 1
            elif word == "message":
                at = self._message(tokens, at + 1, package)
            elif word == "enum":
                at = self._enum(tokens, at + 1, package)
            elif word == "service":
                at = self._skip(tokens, tokens.index("{", at))
            else:
                raise ValueError(f"unexpected {word!r} in a .proto file")

    @staticmethod
    def _skip(tokens: list[str], at: int) -> int:
        """Past the block that opens at `at`."""
        depth = 0
        while True:
            depth += {"{": 1, "}": -1}.get(tokens[at], 0)
            at += 1
            if depth == 0:
                return at

    def _enum(self, tokens: list[str], at: int, scope: str) -> int:
        name, at = f"{scope}.{tokens[at]}", at + 2  # past `{`
        values: set[int] = set()
        while tokens[at] != "}":
            if tokens[at] in ("option", "reserved"):
                at = tokens.index(";", at) + 1
                continue
            number = tokens[at + 2]
            values.add(int(number, 16) if number.startswith("0x") else int(number))
            at = tokens.index(";", at) + 1
        self.enums[name] = values
        return at + (2 if at + 1 < len(tokens) and tokens[at + 1] == ";" else 1)

    def _message(self, tokens: list[str], at: int, scope: str) -> int:
        name, at = f"{scope}.{tokens[at]}", at + 2  # past `{`
        message = self.messages[name] = Message(name)
        oneof: str | None = None
        while True:
            word = tokens[at]
            if word == "}":
                if oneof is None:
                    return at + 1
                oneof, at = None, at + 1
            elif word == "message":
                at = self._message(tokens, at + 1, name)
            elif word == "enum":
                at = self._enum(tokens, at + 1, name)
            elif word in ("reserved", "option"):
                at = tokens.index(";", at) + 1
            elif word == "oneof":
                oneof, at = tokens[at + 1], at + 3
            else:
                repeated = word == "repeated"
                at += repeated or word == "optional"  # proto3 `optional`: presence only
                kind, field_name = tokens[at], tokens[at + 1]
                each = Field(field_name, kind, repeated, oneof)
                message.fields[each.json_name] = each
                at = tokens.index(";", at) + 1

    def _resolve(self, kind: str, within: str) -> str:
        if kind in _SCALARS:
            return kind
        scope = within
        while scope:
            if f"{scope}.{kind}" in self.messages or f"{scope}.{kind}" in self.enums:
                return f"{scope}.{kind}"
            scope = scope.rpartition(".")[0]
        if kind in self.messages or kind in self.enums:
            return kind
        raise ValueError(f"{within}: unknown type {kind}")

    def check(self, value: Any, message: str = REQUEST) -> list[str]:
        """Every way `value` breaks OTLP's JSON encoding of `message` (empty: none)."""
        found: list[str] = []
        self._check(value, self.messages[message], "$", found)
        return found

    def _check(self, value: Any, message: Message, path: str, found: list[str]) -> None:
        if not isinstance(value, dict):
            found.append(f"{path}: not an object ({message.name})")
            return
        oneofs: dict[str, list[str]] = {}
        for key, inner in value.items():
            each = message.fields.get(key)
            if each is None:
                found.append(f"{path}.{key}: no such field of {message.name}")
                continue
            if each.oneof:
                oneofs.setdefault(each.oneof, []).append(key)
            if each.repeated:
                if not isinstance(inner, list):
                    found.append(f"{path}.{key}: not a list")
                    continue
                for n, element in enumerate(inner):
                    self._value(element, each, f"{path}.{key}[{n}]", found)
            else:
                self._value(inner, each, f"{path}.{key}", found)
        found += [f"{path}: oneof {o} has {k}" for o, k in oneofs.items() if len(k) > 1]

    def _value(self, value: Any, each: Field, path: str, found: list[str]) -> None:
        kind = each.type
        if value is None:
            found.append(f"{path}: null")
        elif kind in self.messages:
            self._check(value, self.messages[kind], path, found)
        elif kind in self.enums:
            if type(value) is not int or value not in self.enums[kind]:
                found.append(f"{path}: {value!r} is not an integer of {kind}")
        elif not _scalar(kind, each.name, value):
            found.append(f"{path}: {value!r} is not a {kind} in OTLP JSON")


def _scalar(kind: str, name: str, value: Any) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "bool":
        return isinstance(value, bool)
    if kind in _INT32:
        return type(value) is int and (value >= 0 or not kind.startswith(("u", "fixed")))
    if kind in _INT64:
        if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
            value = int(value)
        return type(value) is int and (value >= 0 or not kind.startswith(("u", "fixed")))
    if kind in ("double", "float"):
        return (isinstance(value, int | float) and not isinstance(value, bool)) or value in (
            "NaN",
            "Infinity",
            "-Infinity",
        )
    if kind == "bytes" and name in _HEX_IDS:
        size = _HEX_IDS[name]
        empty = name == "parent_span_id" and value == ""
        hexed = isinstance(value, str) and re.fullmatch(f"[0-9a-fA-F]{{{size}}}", value)
        return empty or bool(hexed)
    if kind == "bytes":
        try:
            base64.b64decode(str(value), validate=True)
        except (binascii.Error, ValueError):
            return False
        return isinstance(value, str)
    return False


PROTOS = Protos()


@dataclass
class Span:
    """A span the collector took, with its resource's and scope's attributes, decoded."""

    raw: dict[str, Any]
    resource: dict[str, Any]
    scope: dict[str, Any]

    @property
    def name(self) -> str:
        return str(self.raw["name"])

    @property
    def trace(self) -> str:
        return str(self.raw["traceId"]).lower()

    @property
    def id(self) -> str:
        return str(self.raw["spanId"]).lower()

    @property
    def parent(self) -> str | None:
        return str(self.raw.get("parentSpanId") or "").lower() or None

    @property
    def attributes(self) -> dict[str, Any]:
        return decoded(self.raw.get("attributes", []))


@dataclass
class Point:
    """A metric data point the collector took, with its metric, its type and its resource."""

    metric: dict[str, Any]
    kind: str  # sum | histogram | gauge
    data: dict[str, Any]  # the Sum, Histogram or Gauge it is a point of
    raw: dict[str, Any]
    resource: dict[str, Any]

    @property
    def name(self) -> str:
        return str(self.metric["name"])

    @property
    def attributes(self) -> dict[str, Any]:
        return decoded(self.raw.get("attributes", []))

    @property
    def value(self) -> float:
        """A sum's value, or a histogram's sum."""
        if self.kind == "histogram":
            return float(self.raw["sum"])
        return float(self.raw["asInt"] if "asInt" in self.raw else self.raw["asDouble"])


def decoded(pairs: list[dict[str, Any]]) -> dict[str, Any]:
    """OTLP KeyValues as a dict of plain values (int64 strings as ints)."""
    out: dict[str, Any] = {}
    for pair in pairs:
        ((kind, value),) = pair["value"].items()
        out[pair["key"]] = int(value) if kind == "intValue" else value
    return out


class FakeCollector:
    def __init__(self) -> None:
        self.spans: list[Span] = []
        self.bodies: list[bytes] = []
        self.violations: list[str] = []
        self.points: list[Point] = []
        self.paths: list[str] = []  # the path of each request taken
        self.refusing = False
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _answer(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                collector._refuse(f"GET {self.path}")
                self._answer(405, {"code": 12, "message": "method not allowed"})

            def do_POST(self) -> None:
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with collector._lock:
                    collector.bodies.append(data)
                expected = REQUESTS.get(self.path.split("?", 1)[0])
                if expected is None:
                    collector._refuse(f"POST to {self.path}")
                    return self._answer(404, {"code": 5, "message": "not found"})
                media = (self.headers.get("Content-Type") or "").split(";")[0].strip()
                if media != "application/json":
                    collector._refuse(f"media type {media!r}")
                    return self._answer(415, {"code": 3, "message": "unsupported media type"})
                if collector.refusing:
                    return self._answer(503, {"code": 14, "message": "unavailable"})
                try:
                    request = json.loads(data)
                except ValueError:
                    collector._refuse("a body that is not JSON")
                    return self._answer(400, {"code": 3, "message": "not JSON"})
                broken = PROTOS.check(request, expected)
                if broken:
                    collector._refuse(*broken)
                    return self._answer(400, {"code": 3, "message": "invalid request"})
                collector._keep(request)
                collector.paths.append(self.path)
                return self._answer(200, {})

        return Handler

    def _refuse(self, *why: str) -> None:
        with self._lock:
            self.violations += why

    def _keep(self, request: dict[str, Any]) -> None:
        with self._lock:
            for resource in request.get("resourceSpans", []):
                held = decoded(resource.get("resource", {}).get("attributes", []))
                for scope in resource.get("scopeSpans", []):
                    named = scope.get("scope", {})
                    self.spans += [Span(s, held, named) for s in scope.get("spans", [])]
            for resource in request.get("resourceMetrics", []):
                held = decoded(resource.get("resource", {}).get("attributes", []))
                for scope in resource.get("scopeMetrics", []):
                    for metric in scope.get("metrics", []):
                        for kind in ("sum", "histogram", "gauge"):
                            data = metric.get(kind)
                            if data is not None:
                                self.points += [
                                    Point(metric, kind, data, p, held)
                                    for p in data.get("dataPoints", [])
                                ]

    def sent(self) -> str:
        """Every body sent, as text: what a test searches for what must never be sent."""
        with self._lock:
            return "\n".join(body.decode(errors="replace") for body in self.bodies)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@contextmanager
def collecting() -> Iterator[FakeCollector]:
    """A running collector, stopped at the end."""
    collector = FakeCollector()
    thread = threading.Thread(target=collector._server.serve_forever, daemon=True)
    thread.start()
    try:
        yield collector
    finally:
        collector.close()
