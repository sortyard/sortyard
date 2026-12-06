"""API service — the only door (design §4): console, agents and conductor are all its clients.

Endpoints:
  GET /healthz   200 while the process serves requests.
  GET /readyz    200 when Postgres answers, 503 otherwise (the Kubernetes readiness gate).
  GET /v1/info   name, version and the services of this package.
  GET /metrics   the service's metrics in the Prometheus text format (sortyard.telemetry):
                 requests and their durations by operation, project and status. A scrape
                 carries the bearer token SORTYARD_METRICS_TOKEN; with none set, nothing is
                 served (404), as this port is every caller's. The project
                 label is the path's, the path item's stored one or the admission body's, and
                 only a project record of the workspace (never a string an item merely
                 stores), read once the caller was let through (empty on a 401). Each
                 request is also one span sent to the OTLP collector named by
                 OTEL_EXPORTER_OTLP_ENDPOINT, linking the caller's `traceparent` (never joining its
                 trace: the span's trace is one the caller's fixes within its workspace).
  /v1/workspaces/{workspace_id}/...   the Phase 1 REST surface of spec/openapi.json — tasks,
                 lanes, policy read paths, the DecisionLog, decisions, a build worker's stage-run
                 calls, findings, the Integrator instruction, role bindings and service-account
                 tokens — behind bearer tokens and the §7 permission matrix (sortyard.api).

Item change requests (`.../items/{item_id}/requests`) are sent to the item's workflow as a
signal, through the workflow engine at SORTYARD_ENGINE_TARGET (host:port). Without it the
service still serves everything else and answers those requests 503.

Admission (`POST .../items`) checks an item against the lane capability files in the directory
SORTYARD_LANES_DIR (`*.toml`, the files the kernel service reads) and starts its workflow on
that engine. Without both settings admission is answered 503.

Browser sign-in (owner intent I111): ``/v1/auth``, ``/v1/auth/start``, ``/v1/auth/callback`` and
``/v1/auth/sign-out`` sign people in through the configured auth adapter and keep the session as a
cookie (sortyard.api.signin, on with SORTYARD_AUTH_PUBLIC_URL). ``sortyard-api --declare-owner
<workspace> --issuer URL --email ADDRESS`` (or ``--subject``) declares a workspace's first owner,
who claims it by signing in; it prints an optional single-use claim code too.

Operator credential (machines and break-glass): ``sortyard-api --issue-operator-token
<role-binding-id>`` prints a bearer token for an admin/operator/viewer/filer RoleBinding. The
binding, its operator, the workspace and its projects come from ``sortyard-api --bootstrap FILE``
(sortyard.api.bootstrap): it creates what a declaration file names and the database lacks.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import pathlib
import re
import signal
import socket
import struct
import sys
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import FrameType
from typing import Any

import psycopg
import psycopg.conninfo

from sortyard import __version__, principals, secrets, telemetry
from sortyard.api import auth, bootstrap, handlers, routing, signin
from sortyard.api.store import ApiError
from sortyard.api.subscription_ports import ClaudeChannel, CodexIssuer
from sortyard.auth import AuthConfigError
from sortyard.engine.blocking import BlockingEngine
from sortyard.kernel import capabilities
from sortyard.kernel.item import start_item
from sortyard.kernel.states import StateTable, shipped, with_checking_limit
from sortyard.lane.jobs import KubeJobs
from sortyard.secrets.kubernetes import namespace_of
from sortyard.services import SERVICES
from sortyard.services.claude_signin import ApiChannel
from sortyard.services.codex_auth import HttpCodexIssuer

log = logging.getLogger("sortyard.api")
SERVICE = "sortyard-api"

# The Postgres SSLRequest message: length 8, code 80877103. Any Postgres server answers it with
# a single byte, 'S' or 'N', before authentication, so readiness proves "a Postgres is there"
# without credentials or a driver.
SSL_REQUEST = struct.pack("!ii", 8, 80877103)


@dataclass(frozen=True)
class Config:
    host: str = "0.0.0.0"
    port: int = 8080
    database_host: str = "localhost"
    database_port: int = 5432
    database_timeout_seconds: float = 2.0
    database_name: str | None = None
    database_user: str | None = None
    database_password: str | None = None
    token_ttl_seconds: int = auth.DEFAULT_TTL_SECONDS
    #: host:port of the workflow engine. Unset: the service runs without one, and a change
    #: request for an item is answered 503.
    engine_target: str | None = None
    #: The directory of lane capability files (`*.toml`). Unset: admission is answered 503.
    lanes_dir: str | None = None
    #: The workspace the installation's credentials belong to (the credential operations answer
    #: only there, 404 elsewhere). Unset: every credential operation answers 503.
    credential_workspace: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Config:
        return cls(
            host=env.get("SORTYARD_API_HOST", cls.host),
            port=int(env.get("SORTYARD_API_PORT", cls.port)),
            database_host=env.get("SORTYARD_DATABASE_HOST", cls.database_host),
            database_port=int(env.get("SORTYARD_DATABASE_PORT", cls.database_port)),
            database_name=env.get("SORTYARD_DATABASE_NAME") or None,
            database_user=env.get("SORTYARD_DATABASE_USER") or None,
            database_password=env.get("SORTYARD_DATABASE_PASSWORD") or None,
            token_ttl_seconds=int(env.get("SORTYARD_API_TOKEN_TTL_SECONDS", cls.token_ttl_seconds)),
            engine_target=env.get("SORTYARD_ENGINE_TARGET") or None,
            lanes_dir=env.get("SORTYARD_LANES_DIR") or None,
            credential_workspace=env.get("SORTYARD_CREDENTIAL_WORKSPACE") or None,
        )

    def conninfo(self) -> str:
        """libpq connection string; fields left unset fall back to the PG* variables."""
        fields: dict[str, Any] = {
            "host": self.database_host,
            "port": self.database_port,
            "dbname": self.database_name,
            "user": self.database_user,
            "password": self.database_password,
            "connect_timeout": max(1, int(self.database_timeout_seconds)),
        }
        return psycopg.conninfo.make_conninfo(**{k: v for k, v in fields.items() if v is not None})


def postgres_answers(host: str, port: int, timeout: float) -> bool:
    """True when the listener at host:port speaks the Postgres protocol."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as conn:
            conn.settimeout(timeout)
            conn.sendall(SSL_REQUEST)
            return conn.recv(1) in (b"S", b"N")
    except OSError:
        return False


CONSOLE_ROOT = pathlib.Path(__file__).resolve().parent.parent / "console" / "static"
#: A built asset carries its content hash behind an explicit marker (`index.hash-DOiHJBWJ.js`, set
#: by console/vite.config.ts): safe to cache for good. The name is never guessed from the hash's
#: letters, so a plain file such as `logo-FreeDark.svg` stays no-cache.
HASHED_ASSET = re.compile(r"^assets/[^/]+\.hash-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$")
CONSOLE_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".map": "application/json",
}


def decode_fully(text: str) -> str:
    """`text` with percent-escapes decoded until none is left, in one linear pass: every decoded
    character goes back onto the input to be rescanned, and each decoding shortens the input."""
    pending = list(reversed(text))
    out: list[str] = []
    hexdigits = "0123456789abcdefABCDEF"
    while pending:
        char = pending.pop()
        escape = char == "%" and len(pending) >= 2
        if escape and pending[-1] in hexdigits and pending[-2] in hexdigits:
            high = pending.pop()
            low = pending.pop()
            decoded = chr(int(high + low, 16))
            # The new character may complete an escape begun by the two characters before it
            # (`%%32e`): put them back to be rescanned. Each decoding shortens the text by two,
            # so the rescans stay linear.
            back = [out.pop() for _ in range(min(2, len(out)))]
            pending.append(decoded)
            pending.extend(back)
        else:
            out.append(char)
    return "".join(out)


def console_file(sub: str) -> tuple[pathlib.Path, str] | None:
    """The file under the console's static directory that `sub` (the path after /console/, still
    percent-encoded) names, and its relative name; index.html for any path that names no file.
    None when the path tries to leave the directory."""
    decoded = urllib.parse.unquote(sub)
    # Further decodings are only checked, to refuse encoded traversal however deeply nested.
    text = decode_fully(decoded)
    if "\x00" in text or "\\" in text or ".." in text.split("/"):
        return None
    root = CONSOLE_ROOT.resolve()
    if any(segment in ("", ".") for segment in decoded.split("/")):
        # An empty or dot segment is no file name (pathlib would drop it): a client route.
        return root / "index.html", "index.html"
    try:
        candidate = (root / decoded).resolve()
        if candidate != root and not candidate.is_relative_to(root):
            return None
        if decoded and not decoded.endswith("/") and candidate.is_file():
            return candidate, candidate.relative_to(root).as_posix()
    except OSError:
        pass  # a name too long for the filesystem names no file: a client route
    return root / "index.html", "index.html"


def accepts_gzip(fields: list[str]) -> bool:
    """Whether the Accept-Encoding fields allow gzip: its own q-value, else the `*` one."""
    quality: dict[str, float] = {}
    for part in ",".join(fields).split(","):
        coding, *params = (piece.strip() for piece in part.split(";"))
        value = 1.0
        for param in params:
            name, _, number = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    value = float(number.strip())
                except ValueError:
                    value = 0.0
        if coding:
            quality.setdefault(coding.lower(), value)
    return quality.get("gzip", quality.get("*", 0.0)) > 0


Connect = Callable[[], "psycopg.Connection[Any]"]


def load_lanes(directory: str) -> dict[str, capabilities.Lane]:
    """Every lane capability file (`*.toml`) of a directory, by lane name. A file that breaks
    a rule, or a lane declared twice, is an error: the service does not start on it."""
    lanes: dict[str, capabilities.Lane] = {}
    for path in sorted(pathlib.Path(directory).glob("*.toml")):
        lane = capabilities.load(path.read_text())
        if lane.name in lanes:
            raise capabilities.CapabilityError("duplicate", f"lane {lane.name!r} in {path.name}")
        lanes[lane.name] = lane
    return lanes


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        config: Config,
        connect: Connect | None = None,
        signal_item: handlers.SignalItem | None = None,
        kernel: handlers.Kernel | None = None,
        credentials: secrets.CredentialStore | None = None,
        codex: CodexIssuer | None = None,
        claude: ClaudeChannel | None = None,
        sign_in: signin.SignIn | None = None,
    ) -> None:
        self.config = config
        # Browser sign-in through the auth adapter (sortyard.api.signin); None: off.
        self.sign_in = sign_in
        # The credential store, opened on first use (SORTYARD_CREDENTIAL_STORE): a store that
        # cannot be opened answers the credential operations 503 and nothing else.
        self._credentials = credentials
        self._credentials_lock = threading.Lock()
        # The Codex issuer the subscription sign-in calls (SORTYARD_CODEX_ISSUER overrides it).
        self.credential_access = handlers.CredentialAccess(
            self.credential_store,
            config.credential_workspace,
            codex if codex is not None else HttpCodexIssuer.from_env(),
            claude,
        )
        self.connect: Connect = connect or (lambda: psycopg.connect(config.conninfo()))
        self.metrics = telemetry.Registry()
        self.metrics_token = telemetry.metrics_token()
        self.requests = self.metrics.counter(
            "sortyard_api_requests_total",
            "API requests answered, by operation, project and status.",
            ("operation", "project", "status"),
        )
        self.request_seconds = self.metrics.histogram(
            "sortyard_api_request_duration_seconds",
            "Seconds to answer an API request, by operation and project.",
            ("operation", "project"),
            telemetry.REQUEST_BUCKETS,
        )
        # One span per API request, sent to the OTLP collector the environment names.
        self.tracer = telemetry.Tracer.from_env(SERVICE, self.metrics, os.environ)
        # Projects seen to exist, by workspace (the label's values, bounded by what is stored).
        self._projects: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._projects_lock = threading.Lock()
        self.signal_item = signal_item
        self.kernel = kernel
        self._engine: BlockingEngine | None = None
        if signal_item is None and config.engine_target:
            engine = self._engine = BlockingEngine(config.engine_target)
            self.signal_item = engine.signal
            if kernel is None and config.lanes_dir:

                def starter(table: StateTable | None) -> Callable[[str, str, str], None]:
                    def start(tenant: str, item: str, risk_tier: str) -> None:
                        engine.call(
                            lambda e: start_item(
                                e, item, tenant=tenant, risk_tier=risk_tier, table=table
                            )
                        )

                    return start

                lanes = load_lanes(config.lanes_dir)
                self.kernel = handlers.Kernel(
                    lanes,
                    starter(None),
                    {
                        name: starter(with_checking_limit(shipped(), lane.check_limit))
                        for name, lane in lanes.items()
                        if lane.check_limit is not None
                    },
                )
        super().__init__((config.host, config.port), Handler)

    def credential_store(self) -> secrets.CredentialStore:
        with self._credentials_lock:
            if self._credentials is None:
                self._credentials = secrets.open_store()
            return self._credentials

    def server_close(self) -> None:
        super().server_close()
        if self._engine is not None:
            self._engine.close()
        self.tracer.close()  # the spans still buffered go out before the process stops

    def project_label(self, operation: str, params: Mapping[str, str], raw: bytes) -> str:
        """The project a request was about, when the workspace has a project record of it (a
        project an item merely stores is not one); else empty.

        The project is the path's, else the stored item's of the path's item, else, for an
        admission only (`_BODY_NAMES_PROJECT`), the body's `project_id`: another operation's
        body may name a project it is not about (a filter, an extension's scope), so it is
        never read for the label. Telemetry never fails the request it watches."""
        workspace = params.get("workspace_id")
        if not workspace:
            return ""
        try:
            named = params.get("project_id")
            if named is None and raw and operation in _BODY_NAMES_PROJECT:
                body = json.loads(raw)
                if isinstance(body, dict) and isinstance(body.get("project_id"), str):
                    named = body["project_id"]
            if named is not None:
                key = (workspace, named)
                with self._projects_lock:
                    if key in self._projects:
                        self._projects.move_to_end(key)
                        return named
            with self.connect() as conn:
                if named is not None:
                    row = conn.execute(_KNOWN_PROJECT, [workspace, named])
                elif params.get("item_id"):
                    row = conn.execute(_ITEM_PROJECT, [workspace, params["item_id"]])
                else:
                    return ""
                found = row.fetchone()
        except Exception:
            log.debug("no project label", exc_info=True)
            return ""
        if not found or found[0] is None:
            return ""
        project = str(found[0])
        with self._projects_lock:
            self._projects[(workspace, project)] = None
            while len(self._projects) > _PROJECTS_KEPT:
                self._projects.popitem(last=False)
        return project

    def request_span(
        self,
        traceparent: str | None,
        workspace: str | None,
        operation: str,
        method: str,
        project: str,
        status: int,
        start: datetime,
        end: datetime,
        vetted: bool = True,
    ) -> None:
        """The request's span, a root span that links the caller's W3C `traceparent`.

        A caller's trace id is never the span's own: an item's trace id is derived (so
        guessable), and a caller could otherwise place spans in another workspace's item trace.
        The span's trace is instead one fixed by the caller's trace id within the path's
        workspace (a caller's requests still share one trace), and the caller's context is a
        link; with no workspace, or no well-formed context, the trace is a fresh one."""
        parent = _TRACEPARENT.fullmatch((traceparent or "").strip().lower())
        if parent is not None and workspace:
            trace = telemetry.trace_id("api-caller", workspace, parent.group(1))
            links = [(parent.group(1), parent.group(2))]
        else:
            trace, links = os.urandom(16).hex(), []
        self.tracer.span(
            operation,
            trace=trace,
            span=os.urandom(8).hex(),
            links=links,
            start=start,
            end=end,
            kind=telemetry.SPAN_KIND_SERVER,
            attributes={
                "http.request.method": method,
                "http.response.status_code": status,
                "sortyard.operation": operation,
                "sortyard.project": project or None,
            },
            error=status >= 500,
            vetted=vetted,
        )


# A W3C trace context header: version 00, the trace id and the parent span id, both non-zero.
_TRACEPARENT = re.compile(r"00-((?!0{32})[0-9a-f]{32})-((?!0{16})[0-9a-f]{16})-[0-9a-f]{2}")
_PROJECTS_KEPT = 10_000
# The operations whose body's `project_id` is the project the request admits into: an item and
# a backlog entry. No other operation's body is read for the project label.
_BODY_NAMES_PROJECT = frozenset({"admitItem", "createBacklogEntry"})
# A label is only ever a project of the workspace's project records, which only those let
# create projects write: never a string an item stores (an item's project is checked at its
# admission only, and the record may be gone since), so no caller widens the label's values.
_KNOWN_PROJECT = "SELECT id FROM sortyard.project WHERE workspace_id = %s AND id = %s"
_ITEM_PROJECT = (
    "SELECT p.id FROM sortyard.item AS i JOIN sortyard.project AS p"
    "   ON (p.workspace_id, p.id) = (i.workspace_id, i.project_id)"
    " WHERE i.workspace_id = %s AND i.id = %s"
)


@dataclass(frozen=True)
class _Answer:
    """An operation's answer before it is written, and the request body it read."""

    status: HTTPStatus
    body: object
    content_type: str
    raw: bytes
    # The caller was let through into its own workspace (routing.Answer.authorized).
    authorized: bool = False


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = f"sortyard-api/{__version__}"

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._json(HTTPStatus.OK, {"status": "ok"})
        elif path == "/readyz":
            cfg = self.server.config
            if postgres_answers(cfg.database_host, cfg.database_port, cfg.database_timeout_seconds):
                self._json(HTTPStatus.OK, {"status": "ready", "database": "ok"})
            else:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"status": "unavailable", "database": "unreachable"},
                )
        elif path == "/metrics":
            # On the API's own port, which every caller reaches: its project-labelled series
            # are served only behind the scrape token, never to anyone when none is set.
            token = self.server.metrics_token
            if not token:
                self._json(HTTPStatus.NOT_FOUND, {"error": "metrics_need_scrape_token"})
                return
            if not telemetry.authorized(self.headers.get("Authorization"), token):
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            body = self.server.metrics.render().encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", telemetry.CONTENT_TYPE)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/v1/info":
            self._json(
                HTTPStatus.OK,
                {"name": "sortyard", "version": __version__, "services": sorted(SERVICES)},
            )
        elif path.startswith("/console/"):
            self._console(path[len("/console/") :])
        elif path == signin.INFO_PATH:
            self._reply(signin.info(self.server.sign_in))
        elif path == signin.CALLBACK_PATH:
            query = self.path.partition("?")[2]
            self._reply(
                signin.callback(self.server.sign_in, self.server.connect, self._headers(), query)
            )
        else:
            self._operation("GET")

    def _console_missing(self) -> None:
        payload = json.dumps({"error": "not_found"}).encode()
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Type", "application/json")
        for key, value in CONSOLE_HEADERS.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _console_not_built(self) -> None:
        payload = json.dumps(
            {
                "error": "console_not_built",
                "detail": "this install has no console: it is built from console/ "
                "(npm ci && npm run build), as the image build does",
            }
        ).encode()
        self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
        self.send_header("Content-Type", "application/json")
        for key, value in CONSOLE_HEADERS.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _console(self, sub: str) -> None:
        # The bundle is a build output (SY-DEC-030): an install from source without it serves
        # everything else and says so here.
        if not (CONSOLE_ROOT / "index.html").is_file():
            self._console_not_built()
            return
        found = console_file(sub)
        if found is None:
            self._console_missing()
            return
        file, name = found
        gz = file.with_name(file.name + ".gz")
        use_gz = accepts_gzip(self.headers.get_all("Accept-Encoding", []))
        try:
            root = CONSOLE_ROOT.resolve()
            use_gz = use_gz and gz.is_file() and gz.resolve().is_relative_to(root)
            if not file.resolve().is_relative_to(root):
                raise OSError("outside static")
            payload = (gz if use_gz else file).read_bytes()
        except OSError:
            self._console_missing()
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", CONTENT_TYPES.get(file.suffix, "application/octet-stream"))
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        for key, value in CONSOLE_HEADERS.items():
            self.send_header(key, value)
        cache = "public, max-age=31536000, immutable" if HASHED_ASSET.match(name) else "no-cache"
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == signin.START_PATH:
            length = int(self.headers.get("Content-Length") or 0)
            if length > signin.MAX_FORM:
                self.close_connection = True
                self._reply(signin.Reply(413))
                return
            raw = self.rfile.read(length) if length > 0 else b""
            self._reply(
                signin.start(self.server.sign_in, self.server.connect, self._headers(), raw)
            )
        elif path == signin.SIGN_OUT_PATH:
            length = int(self.headers.get("Content-Length") or 0)
            if 0 < length <= signin.MAX_FORM:
                self.rfile.read(length)
            elif length:
                self.close_connection = True
            self._reply(signin.sign_out(self.server.sign_in, self.server.connect, self._headers()))
        else:
            self._operation("POST")

    def _headers(self) -> dict[str, str]:
        return {k: v for k, v in self.headers.items()}

    def _reply(self, reply: signin.Reply) -> None:
        self.send_response(reply.status)
        for key, value in reply.headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(reply.body)))
        self.end_headers()
        self.wfile.write(reply.body)

    def do_PATCH(self) -> None:
        self._operation("PATCH")

    def do_PUT(self) -> None:
        self._operation("PUT")

    def do_DELETE(self) -> None:
        self._operation("DELETE")

    def _operation(self, method: str) -> None:
        started, wall = time.monotonic(), datetime.now(UTC)
        routed = routing.match(method, self.path.split("?", 1)[0])
        operation = routed[0].operation_id if routed else "unrouted"
        answer: _Answer | None = None
        try:
            answer = self._answer(method)
        finally:
            # Counted before the answer is written: a caller that has its answer finds the
            # request in the metrics and the spans it reads next.
            status = answer.status if answer else HTTPStatus.INTERNAL_SERVER_ERROR
            seconds = time.monotonic() - started
            # The project label is only ever a project the database holds, read only when the
            # caller was let through into the path's workspace: a request refused at
            # authentication or authorization (another workspace's token included), or one
            # naming a project no one has, never looks a project up (the label stays empty).
            project = ""
            if routed is not None and answer is not None and answer.authorized:
                project = self.server.project_label(operation, routed[1], answer.raw)
            labels = {"operation": operation, "project": project}
            self.server.requests.inc(1, **labels, status=str(int(status)))
            self.server.request_seconds.observe(seconds, **labels)
            # A caller's trace context only when it was let through: an unauthenticated one
            # never places a span in a trace (an item's trace id is derived, so guessable).
            authorized = answer is not None and answer.authorized
            self.server.request_span(
                self.headers.get("traceparent") if authorized else None,
                routed[1].get("workspace_id") if routed is not None else None,
                operation,
                method,
                project,
                int(status),
                wall,
                wall + timedelta(seconds=seconds),
                vetted=authorized,
            )
        self._json(answer.status, answer.body, answer.content_type)

    def _answer(self, method: str) -> _Answer:
        """The answer to the request, not yet written, with the body it read."""
        length = int(self.headers.get("Content-Length") or 0)
        limit = routing.body_limit(method, self.path)
        if limit is not None and length > limit:
            # Refused unread: the connection is closed rather than drained.
            self.close_connection = True
            problem = routing.problem(
                ApiError(413, "Content Too Large", f"the body may be at most {limit} bytes", "size")
            )
            return _Answer(HTTPStatus(problem.status), problem.body, problem.content_type, b"")
        raw = self.rfile.read(length) if length > 0 else b""
        answer = routing.dispatch(
            method,
            self.path,
            {k: v for k, v in self.headers.items()},
            raw,
            self.server.connect,
            self.server.config.token_ttl_seconds,
            self.server.signal_item,
            self.server.kernel,
            self.server.credential_access,
        )
        if answer is None:
            return _Answer(HTTPStatus.NOT_FOUND, {"error": "not_found"}, "application/json", raw)
        return _Answer(
            HTTPStatus(answer.status), answer.body, answer.content_type, raw, answer.authorized
        )

    def _json(
        self, status: HTTPStatus, body: object, content_type: str = "application/json"
    ) -> None:
        payload = b"" if status == HTTPStatus.NO_CONTENT else json.dumps(body).encode()
        self.send_response(status)
        if payload:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        # The sign-in callback's query carries the issuer's code and state: never logged.
        line = format % args
        if signin.CALLBACK_PATH in line:
            line = re.sub(r"(/v1/auth/callback)\?\S*", r"\1?…", line)
        log.info("%s %s", self.address_string(), line)


def make_server(
    config: Config,
    connect: Connect | None = None,
    signal_item: handlers.SignalItem | None = None,
    kernel: handlers.Kernel | None = None,
    credentials: secrets.CredentialStore | None = None,
    codex: CodexIssuer | None = None,
    claude: ClaudeChannel | None = None,
    sign_in: signin.SignIn | None = None,
) -> Server:
    return Server(config, connect, signal_item, kernel, credentials, codex, claude, sign_in)


def claude_channel(environ: Mapping[str, str] = os.environ) -> ClaudeChannel | None:
    """The API's side of the Claude sign-in channel when the chart turned the sign-in on
    (kernel.signIn.image sets SORTYARD_CLAUDE_SIGN_IN), else None: startClaudeSignIn then
    answers 503 sign_in_unavailable. The channel Secret is in the worker namespace."""
    if not environ.get("SORTYARD_CLAUDE_SIGN_IN"):
        return None
    try:
        client = KubeJobs.in_cluster(namespace_of(environ), environ=environ)
    except (KeyError, OSError, ValueError) as error:
        log.warning("no Claude sign-in channel: %s", type(error).__name__)
        return None
    return ApiChannel(client)


def issue_operator_token(config: Config, role_binding_id: str, ttl_seconds: int) -> int:
    """Print a bearer token for an operator RoleBinding (the interim operator credential)."""
    lifetime = min(ttl_seconds, config.token_ttl_seconds)
    if lifetime <= 0:
        print(
            f"sortyard-api: token lifetime must be positive (got {lifetime} seconds)",
            file=sys.stderr,
        )
        return 1
    try:
        with psycopg.connect(config.conninfo()) as conn:
            issued = auth.issue_operator_token(conn, role_binding_id, lifetime)
    except (ValueError, psycopg.Error) as exc:
        print(f"sortyard-api: {exc}", file=sys.stderr)
        return 1
    print(issued.token)
    return 0


def declare_owner(
    config: Config, workspace_id: str, issuer: str, email: str, subject: str, ttl_seconds: int
) -> int:
    """Declare a workspace's first owner and print the single-use claim code for that human
    (SY-DEC-028 (4).3, amended for I111): their matching sign-in claims the workspace by
    itself; the code is optional ("I have an owner claim code")."""
    try:
        with psycopg.connect(config.conninfo()) as conn:
            claim = principals.declare_owner(
                conn,
                workspace_id,
                issuer,
                email=email or None,
                subject=subject or None,
                ttl=dt.timedelta(seconds=ttl_seconds),
            )
    except ApiError as error:
        print(f"sortyard-api: {error.detail}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"sortyard-api: {exc}", file=sys.stderr)
        return 1
    print(claim.code)
    print(f"sortyard-api: claim {claim.id} expires {claim.expires_at.isoformat()}", file=sys.stderr)
    return 0


def provisional_installation(env: Mapping[str, str]) -> dict[str, Any]:
    """The installation record the bootstrap's workspace hangs off, when none exists yet.

    Until the definitions loader seeds the real one (SORTYARD-12), this clearly-marked
    placeholder stands in; ``.invalid`` hosts (RFC 2606) stand in for unknown endpoints. Its
    name keeps the text it was first stored with, so an existing record still compares equal.
    """
    namespace = env.get("SORTYARD_NAMESPACE", "sortyard")
    return {
        "id": env.get("SORTYARD_INSTALLATION_ID", "inst-sortyard"),
        "name": "provisional (created by the shadow conductor until the installation is seeded)",
        "cluster": {"name": env.get("SORTYARD_CLUSTER_NAME", "unknown")},
        "namespaces": {"control_plane": namespace, "workers": namespace},
        "storage": {"storage_class": ""},
        "ingress": {"host": "sortyard.invalid"},
        "auth_provider": {
            "kind": "oidc",
            "issuer": "https://sortyard.invalid/",
            "client_id": "sortyard-console",
        },
    }


def run_bootstrap(config: Config, source: str, env: Mapping[str, str] = os.environ) -> int:
    """Create what the declaration at `source` (a path, or `-` for standard input) names and
    the database lacks; print each object created or left as it was. Refused: each reason on
    standard error, nothing written, exit 1."""
    installation = provisional_installation(env)
    try:
        text = sys.stdin.read() if source == "-" else pathlib.Path(source).read_text()
        declaration = bootstrap.parse(text, installation["id"])
        with psycopg.connect(config.conninfo()) as conn:
            outcome = bootstrap.apply(conn, declaration, installation)
    except bootstrap.Refused as refused:
        for reason in refused.reasons:
            print(f"sortyard-api: refused: {reason}", file=sys.stderr)
        print("sortyard-api: nothing was written", file=sys.stderr)
        return 1
    except (OSError, UnicodeDecodeError, psycopg.Error) as exc:
        print(f"sortyard-api: {exc}", file=sys.stderr)
        print("sortyard-api: nothing was written", file=sys.stderr)
        return 1
    for verb, names in (("created", outcome.created), ("unchanged", outcome.unchanged)):
        for name in names:
            print(f"{verb} {name}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sortyard-api",
        description="Sortyard API service. Configured by SORTYARD_API_* and "
        "SORTYARD_DATABASE_* environment variables.",
    )
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument(
        "--issue-operator-token",
        metavar="ROLE_BINDING_ID",
        help="print a bearer token for an admin/operator/viewer/filer RoleBinding and exit "
        "(the interim operator credential until OIDC sessions)",
    )
    parser.add_argument(
        "--ttl",
        type=int,
        default=auth.OPERATOR_TTL_SECONDS,
        metavar="SECONDS",
        help="lifetime of a token from --issue-operator-token (default 43200)",
    )
    commands.add_argument(
        "--declare-owner",
        metavar="WORKSPACE_ID",
        help="declare the first owner of a workspace that has none: their matching sign-in "
        "claims it; also prints an optional single-use claim code; needs --issuer and --email "
        "or --subject",
    )
    parser.add_argument("--issuer", default="", help="with --declare-owner: the issuer URL")
    parser.add_argument(
        "--email", default="", help="with --declare-owner: the owner's verified email"
    )
    parser.add_argument(
        "--subject", default="", help="with --declare-owner: the owner's subject at the issuer"
    )
    parser.add_argument(
        "--claim-ttl",
        type=int,
        default=int(principals.CLAIM_TTL.total_seconds()),
        metavar="SECONDS",
        help="with --declare-owner: how long the declaration (and its optional code) lives "
        "(default 86400, at most 7 days)",
    )
    commands.add_argument(
        "--bootstrap",
        metavar="FILE",
        help="create the workspace, projects, operators and role bindings the TOML declaration "
        "FILE names (- for standard input) where they are missing, and exit; an existing "
        "object with different content is refused, never overwritten",
    )
    args = parser.parse_args(argv)
    # `is not None`: an empty value (an unset variable in a Job's args) is a mistake to refuse,
    # not a reason to start serving.
    if args.bootstrap is not None:
        if not args.bootstrap:
            parser.error("--bootstrap needs a file path (or - for standard input)")
        return run_bootstrap(Config.from_env(), args.bootstrap)
    if args.declare_owner is not None:
        if not args.declare_owner or not args.issuer or not (args.email or args.subject):
            parser.error("--declare-owner needs a workspace id, --issuer and --email or --subject")
        return declare_owner(
            Config.from_env(),
            args.declare_owner,
            args.issuer,
            args.email,
            args.subject,
            args.claim_ttl,
        )
    if args.issue_operator_token is not None:
        if not args.issue_operator_token:
            parser.error("--issue-operator-token needs a role binding id")
        return issue_operator_token(Config.from_env(), args.issue_operator_token, args.ttl)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        secrets.resolve()  # an unknown SORTYARD_CREDENTIAL_STORE stops the service here
    except secrets.CredentialStoreError as error:
        print(f"sortyard-api: {error}", file=sys.stderr)
        return 2
    try:
        sign_in = signin.open_sign_in(os.environ)
    except AuthConfigError as error:
        print(f"sortyard-api: {error}", file=sys.stderr)
        return 2
    server = make_server(Config.from_env(), claude=claude_channel(), sign_in=sign_in)

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("received signal %d, stopping", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    host, port = server.server_address[:2]
    log.info("sortyard-api %s listening on %s:%s", __version__, host, port)
    with server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
