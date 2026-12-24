"""API service — the only door (design §4): console, agents and conductor are all its clients.

Endpoints:
  GET /healthz   200 while the process serves requests.
  GET /readyz    200 when Postgres answers, 503 otherwise (the Kubernetes readiness gate).
  GET /v1/info   name, version and the services of this package.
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

Operator credential (bootstrap and break-glass, SY-DEC-028 (4).3): ``sortyard-api
--issue-operator-token <role-binding-id> --on-behalf-of HUMAN`` prints a bearer token for an
admin/operator/viewer/filer RoleBinding. ``--on-behalf-of`` names the accountable human the token
is issued for and is required: an operator token is a break-glass credential, so one without it is
refused at issue, and the token is flagged ``break_glass`` (every AuditLog entry and ledger Event
of an action it takes carries the flag). A service account gets its token from
``issueServiceAccountToken`` instead and carries no ``--on-behalf-of``. The binding, its operator,
the workspace and its projects come from ``sortyard-api --bootstrap FILE``
(sortyard.api.bootstrap): it creates what a declaration file names and the database lacks.

Acting identity credential (lead decision 2026-12-21): ``sortyard-api --issue-identity-token
<identity-id> --ttl <seconds>`` prints a bearer token bound to one acting identity. A request with
it acts as the identity, on behalf of its principal, with the identity's rights intersected with
its principal's membership (as an acting identity through a session does); it is refused once the
identity is revoked or its principal leaves the workspace. It is not a break-glass token.
``sortyard-api --create-identity NAME --principal PRINCIPAL_ID --kind KIND --rights a,b`` makes
such an identity and prints its id; ``--revoke-identity IDENTITY_ID`` revokes it. Both are
recorded as the command's own act on behalf of the principal, flagged ``break_glass``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import math
import os
import pathlib
import re
import select
import signal
import socket
import struct
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import FrameType
from typing import Any

import psycopg
import psycopg.conninfo

from sortyard import __version__, principals, secrets
from sortyard.api import auth, bootstrap, events, handlers, notify_outbox, routing, signin
from sortyard.api.store import ApiError
from sortyard.api.subscription_ports import ClaudeChannel, CodexIssuer
from sortyard.auth import AuthConfigError
from sortyard.engine.blocking import BlockingEngine
from sortyard.kernel import capabilities, command_ref
from sortyard.kernel.item import MERGE_GATE, merge_gate_routes, start_item, started_run
from sortyard.kernel.states import StateTable
from sortyard.lane.jobs import KubeJobs
from sortyard.secrets.kubernetes import namespace_of
from sortyard.services import SERVICES
from sortyard.services.claude_signin import ApiChannel
from sortyard.services.codex_auth import HttpCodexIssuer

log = logging.getLogger("sortyard.api")

# The Postgres SSLRequest message: length 8, code 80877103. Any Postgres server answers it with
# a single byte, 'S' or 'N', before authentication, so readiness proves "a Postgres is there"
# without credentials or a driver.
SSL_REQUEST = struct.pack("!ii", 8, 80877103)


def exact_json(body: object) -> str:
    """`body` as JSON, a Decimal written as its own JSON number digit for digit (a budget's
    money amounts), never rounded through a float."""
    marks: dict[str, str] = {}
    tag = uuid.uuid4().hex

    def decimal(value: object) -> object:
        if isinstance(value, Decimal) and value.is_finite():
            mark = f"{tag}:{len(marks)}"
            marks[json.dumps(mark)] = format(value, "f")
            return mark
        raise TypeError(f"{type(value).__name__} is not JSON serializable")

    text = json.dumps(body, default=decimal)
    for mark, number in marks.items():
        text = text.replace(mark, number)
    return text


def writable(sock: socket.socket, timeout: float) -> bool:
    """Whether `sock` takes bytes within `timeout` seconds (a stream's chunk waits here, never
    in its send, so authorization is read again between the wait and the send)."""
    poller = select.poll()
    poller.register(sock, select.POLLOUT)
    return bool(poller.poll(max(0, int(timeout * 1000))))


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
    #: Whether the kernel's worker configuration names a storage class for the volume a command
    #: item keeps (the chart sets it with that class). Unset: `keep` is refused at admission.
    command_keep: bool = False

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
            command_keep=env.get("SORTYARD_COMMAND_KEEP") == "true",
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
        # Set when the service closes: every open event stream ends.
        self.closing = threading.Event()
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
        self.signal_item = signal_item
        self.kernel = kernel
        self._engine: BlockingEngine | None = None
        if signal_item is None and config.engine_target:
            engine = self._engine = BlockingEngine(config.engine_target)
            self.signal_item = engine.signal
            if kernel is None and config.lanes_dir:

                def start(tenant: str, item: str, risk_tier: str, table: StateTable) -> None:
                    engine.call(
                        lambda e: start_item(
                            e, item, tenant=tenant, risk_tier=risk_tier, table=table
                        )
                    )

                # The markers `start_item` gives a start of this installation (the merge gate's
                # routes): kept with an item's pin, so a retry starting otherwise is refused.
                self.kernel = handlers.Kernel(
                    load_lanes(config.lanes_dir),
                    start,
                    self.connect,
                    lambda: {MERGE_GATE: merge_gate_routes()},
                    # The start the engine kept for an item, read from its history: what a
                    # retry of an ambiguous start reconciles with, instead of starting again.
                    lambda tenant, item: engine.call(lambda e: started_run(e, item, tenant=tenant)),
                    # The commit of a command item's ref, read by the kernel service, which
                    # alone holds the GitHub Apps' keys (sy-command-runs).
                    lambda repository, ref, keep: engine.call(
                        lambda e: command_ref.ask(e, repository, ref, keep)
                    ),
                    keeps=config.command_keep,
                )
        super().__init__((config.host, config.port), Handler)

    def credential_store(self) -> secrets.CredentialStore:
        with self._credentials_lock:
            if self._credentials is None:
                self._credentials = secrets.open_store()
            return self._credentials

    def server_close(self) -> None:
        self.closing.set()
        super().server_close()
        if self._engine is not None:
            self._engine.close()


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
        length = int(self.headers.get("Content-Length") or 0)
        limit = routing.body_limit(method, self.path)
        if limit is not None and length > limit:
            # Refused unread: the connection is closed rather than drained.
            self.close_connection = True
            problem = routing.problem(
                ApiError(413, "Content Too Large", f"the body may be at most {limit} bytes", "size")
            )
            self._json(HTTPStatus(problem.status), problem.body, problem.content_type)
            return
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
            self.server.sign_in.provider if self.server.sign_in is not None else None,
        )
        if answer is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
        elif isinstance(answer.body, events.EventStream):
            self._event_stream(answer.body)
        else:
            self._json(HTTPStatus(answer.status), answer.body, answer.content_type)

    def _event_stream(self, stream: events.EventStream) -> None:
        """streamEvents (sortyard.api.events): one SSE frame per Event, `id:` its seq and
        `data:` the Event JSON, following the ledger as Events commit, with a keep-alive comment
        when idle. Each read is its own autocommit statement on the stream's one connection;
        the stream ends when the client goes, the database fails, the service closes or its
        caller may no longer read the ledger. Every frame is written in chunks and the caller
        is checked again before every chunk (and at least every `events.RECHECK_SECONDS` while
        idle); each chunk's write has a deadline of at most `events.CHUNK_SECONDS` and never
        past the token's expiry, so a slow reader is sent at most one chunk after its
        authorization is lost, and nothing after the next check."""
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", events.EVENT_STREAM)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        follower = events.Follower(stream)
        closing = self.server.closing
        try:
            conn = self.server.connect()
        except psycopg.Error as exc:
            log.warning("event stream: database unavailable: %s", exc)
            return
        sock = self.connection

        def allowed(conn: Any) -> float | None:
            """When the caller's token expires, read again now (revocation, expiry, role,
            scope), or None when it may no longer read the ledger."""
            return stream.authorized(conn) if stream.authorized is not None else math.inf

        def send(conn: Any, frame: bytes) -> bool:
            """Writes `frame` in chunks of at most `events.CHUNK_BYTES`. Before every chunk it
            waits, at most `events.CHUNK_SECONDS` and never past the token's expiry, for the
            socket to take bytes; then, after that wait and immediately before the send, it
            reads the caller's authorization (revocation, expiry, role, scope) again, and only
            then sends what the socket takes at once, without blocking. False when the stream
            must end (the caller may no longer read, or the frame missed
            `events.WRITE_SECONDS`): nothing more of the frame is sent."""
            rest = memoryview(frame)
            started = time.monotonic()
            while rest:
                expires = allowed(conn)
                if expires is None:
                    return False
                limit = min(
                    expires - time.time(),
                    events.CHUNK_SECONDS,
                    events.WRITE_SECONDS - (time.monotonic() - started),
                )
                if limit <= 0:
                    return False
                if not writable(sock, limit):
                    continue  # nothing was sent: checked again before the next wait
                # The wait may have outlasted a revocation, an expiry or a narrowed scope.
                expires = allowed(conn)
                if expires is None or expires <= time.time():
                    return False
                try:
                    sock.setblocking(False)  # the send itself never waits
                    sent = sock.send(rest[: events.CHUNK_BYTES])
                except (BlockingIOError, InterruptedError):
                    continue
                rest = rest[sent:]
            return True

        try:
            conn.autocommit = True
            self.wfile.flush()
            quiet_since = checked = time.monotonic()
            while not closing.is_set():
                found, more = follower.read(conn)
                for seq, doc in found:
                    data = json.dumps(doc, separators=(",", ":"))
                    if not send(conn, f"id: {seq}\ndata: {data}\n\n".encode()):
                        return
                if found:
                    quiet_since = checked = time.monotonic()
                elif time.monotonic() - quiet_since >= events.KEEPALIVE_SECONDS:
                    if not send(conn, b": keep-alive\n\n"):
                        return
                    quiet_since = checked = time.monotonic()
                elif time.monotonic() - checked >= events.RECHECK_SECONDS:
                    # While idle: the token expired or was revoked, or the member was confined
                    # to a project or lost the role, and the stream ends.
                    if stream.authorized is not None and stream.authorized(conn) is None:
                        return
                    checked = time.monotonic()
                if not more:
                    closing.wait(events.POLL_SECONDS)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass  # the client went
        except psycopg.Error as exc:
            log.warning("event stream ended: %s", exc)
        finally:
            conn.close()

    def _json(
        self, status: HTTPStatus, body: object, content_type: str = "application/json"
    ) -> None:
        payload = b"" if status == HTTPStatus.NO_CONTENT else exact_json(body).encode()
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


#: Seconds between two runs of the outbox's terminal drain (SY-DEC-042 (5).6).
NOTIFY_OUTBOX_DRAIN_SECONDS = 60.0


def drain_ended_outbox(connect: Connect) -> int | None:
    """One run of the notification outbox's terminal drain (`notify_outbox.drain_ended`): the
    count drained, logged; None when the database does not answer (logged, left to the next)."""
    try:
        with connect() as conn:
            drained = notify_outbox.drain_ended(conn)
    except psycopg.Error as error:
        log.warning("notify outbox: terminal drain failed: %s", error)
        return None
    log.info("notify outbox: drained %d ended row(s)", drained)
    return drained


def drain_interval(env: Mapping[str, str]) -> float:
    """SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS (default 60): only a finite number of seconds above
    0 and at most `threading.TIMEOUT_MAX` passes; anything else (nan, inf, 0, a negative, a
    word) is refused before the drain starts, so the timer neither spins nor dies on its wait."""
    raw = env.get("SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS") or ""
    try:
        seconds = float(raw) if raw.strip() else NOTIFY_OUTBOX_DRAIN_SECONDS
    except ValueError:
        seconds = math.nan
    if not (math.isfinite(seconds) and 0 < seconds <= threading.TIMEOUT_MAX):
        raise ValueError(
            "SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS is a finite number of seconds above 0 and"
            f" at most {threading.TIMEOUT_MAX:g}, not {raw!r}"
        )
    return seconds


def start_outbox_drain(
    connect: Connect,
    env: Mapping[str, str] = os.environ,
    stop: threading.Event | None = None,
) -> threading.Thread:
    """Run the outbox's terminal drain once now, then every SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS
    (default 60) on a daemon thread until `stop` is set."""
    seconds = drain_interval(env)
    stopped = stop if stop is not None else threading.Event()
    drain_ended_outbox(connect)

    def tick() -> None:
        while not stopped.wait(seconds):
            try:
                drain_ended_outbox(connect)
            except Exception:  # one failed run never ends the drain: the next tick runs it again
                log.exception("notify outbox: terminal drain failed")

    thread = threading.Thread(target=tick, name="notify-outbox-drain", daemon=True)
    thread.start()
    return thread


def sync_credentials(server: Server) -> bool:
    """Register the credential workspace's shared credentials the store holds in the resolver's
    registry (`credential_precedence.sync_shared`): those stored before it, or by a sign-in
    whose records were not finished. Each credential listing does it again; a store or a
    database that does not answer now is logged and left to the next.

    First, with a store that kept the earlier release's values (the kubernetes store's shared
    Secrets), each is carried over to a value of its own, once (`revision.adopt`, R3): the
    kernel does it too, but an installation with the API alone has no kernel, and its
    credentials would read as not set until then."""
    workspace = server.config.credential_workspace
    if workspace is None:
        return False
    from sortyard import credential_precedence
    from sortyard.secrets import revision
    from sortyard.secrets.revision import Slots

    try:
        store_ = server.credential_store()
        legacy = getattr(store_, "legacy", None)
        names = getattr(store_, "legacy_names", None)
        writers = getattr(store_, "legacy_writers", None)
        if callable(legacy) and callable(names) and callable(writers):
            revision.adopt(server.connect, store_, legacy, workspace, names, writers)
        with server.connect() as conn:
            slots = Slots(store_, server.connect)
            credential_precedence.sync_shared(conn, workspace, slots)
    except Exception as error:
        log.warning("the credential registry was not synced at start: %s", error)
        return False
    return True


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


def issue_operator_token(
    config: Config, role_binding_id: str, ttl_seconds: int, on_behalf_of: str
) -> int:
    """Print a bearer token for an operator RoleBinding (the interim bootstrap/break-glass
    credential). Every operator token names the accountable human it is issued for
    (``--on-behalf-of``), required; the token is flagged break-glass (SY-DEC-028 (4).3)."""
    lifetime = min(ttl_seconds, config.token_ttl_seconds)
    if lifetime <= 0:
        print(
            f"sortyard-api: token lifetime must be positive (got {lifetime} seconds)",
            file=sys.stderr,
        )
        return 1
    try:
        with psycopg.connect(config.conninfo()) as conn:
            issued = auth.issue_operator_token(
                conn, role_binding_id, lifetime, on_behalf_of=on_behalf_of
            )
    except (ValueError, psycopg.Error) as exc:
        print(f"sortyard-api: {exc}", file=sys.stderr)
        return 1
    print(issued.token)
    return 0


def issue_identity_token(config: Config, identity_id: str, ttl_seconds: int) -> int:
    """Print a bearer token bound to one acting identity (lead decision 2026-12-21): an agent
    holding it acts as that identity, on behalf of its principal, with the identity's rights
    intersected with its principal's membership (`auth.issue_identity_token`)."""
    lifetime = min(ttl_seconds, config.token_ttl_seconds)
    if lifetime <= 0:
        print(
            f"sortyard-api: token lifetime must be positive (got {lifetime} seconds)",
            file=sys.stderr,
        )
        return 1
    try:
        with psycopg.connect(config.conninfo()) as conn:
            issued = auth.issue_identity_token(conn, identity_id, lifetime)
    except (ValueError, psycopg.Error) as exc:
        print(f"sortyard-api: {exc}", file=sys.stderr)
        return 1
    print(issued.token)
    return 0


def create_identity(
    config: Config, name: str, principal_id: str, kind: str, rights: Sequence[str]
) -> int:
    """Make an acting identity of a principal, its rights a subset of the principal's, and
    print its id (`principals.create_identity_by_command`)."""
    try:
        with psycopg.connect(config.conninfo()) as conn:
            made = principals.create_identity_by_command(conn, principal_id, kind, name, rights)
    except ApiError as error:
        print(f"sortyard-api: {error.detail}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"sortyard-api: {exc}", file=sys.stderr)
        return 1
    print(made.id)
    return 0


def revoke_identity(config: Config, identity_id: str) -> int:
    """Revoke an acting identity: its tokens are refused from their next request on
    (`principals.revoke_identity_by_command`)."""
    try:
        with psycopg.connect(config.conninfo()) as conn:
            principals.revoke_identity_by_command(conn, identity_id)
    except ApiError as error:
        print(f"sortyard-api: {error.detail}", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"sortyard-api: {exc}", file=sys.stderr)
        return 1
    print(f"revoked {identity_id}")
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
        "(the interim bootstrap/break-glass operator credential until OIDC sessions); needs "
        "--on-behalf-of naming the accountable human",
    )
    commands.add_argument(
        "--issue-identity-token",
        metavar="IDENTITY_ID",
        help="print a bearer token bound to one acting identity and exit: an agent holding it "
        "acts as the identity, on behalf of its principal, with the identity's rights "
        "intersected with its principal's; refused once the identity is revoked or its "
        "principal leaves the workspace",
    )
    commands.add_argument(
        "--create-identity",
        metavar="NAME",
        help="make an acting identity of a principal, print its id and exit; needs --principal, "
        "--kind and --rights; recorded as this command's act on behalf of the principal, "
        "break-glass",
    )
    parser.add_argument(
        "--principal",
        default="",
        metavar="PRINCIPAL_ID",
        help="with --create-identity: the principal the identity acts for",
    )
    parser.add_argument(
        "--kind", default="", help="with --create-identity: the identity's kind, such as agent"
    )
    parser.add_argument(
        "--rights",
        default="",
        metavar="RIGHT[,RIGHT...]",
        help="with --create-identity: the identity's rights, each one the principal holds, of "
        + ", ".join(principals.ACTIONS),
    )
    commands.add_argument(
        "--revoke-identity",
        metavar="IDENTITY_ID",
        help="revoke an acting identity and exit: its tokens are refused from their next request "
        "on; recorded as --create-identity is",
    )
    parser.add_argument(
        "--on-behalf-of",
        default="",
        metavar="HUMAN",
        help="with --issue-operator-token: the accountable human the operator token is issued "
        "for (SY-DEC-028 (4).3, required). An operator token is a break-glass credential; a "
        "service account gets its token from issueServiceAccountToken and takes no --on-behalf-of",
    )
    parser.add_argument(
        "--ttl",
        type=int,
        default=auth.OPERATOR_TTL_SECONDS,
        metavar="SECONDS",
        help="lifetime of a token from --issue-operator-token or --issue-identity-token "
        "(default 43200)",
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
    if args.create_identity is not None:
        rights = [right.strip() for right in args.rights.split(",") if right.strip()]
        if not (args.create_identity and args.principal and args.kind and rights):
            parser.error("--create-identity needs a name, --principal, --kind and --rights")
        return create_identity(
            Config.from_env(), args.create_identity, args.principal, args.kind, rights
        )
    if args.revoke_identity is not None:
        if not args.revoke_identity:
            parser.error("--revoke-identity needs an acting identity id")
        return revoke_identity(Config.from_env(), args.revoke_identity)
    if args.issue_identity_token is not None:
        if not args.issue_identity_token:
            parser.error("--issue-identity-token needs an acting identity id")
        return issue_identity_token(Config.from_env(), args.issue_identity_token, args.ttl)
    if args.issue_operator_token is not None:
        if not args.issue_operator_token:
            parser.error("--issue-operator-token needs a role binding id")
        if not args.on_behalf_of:
            parser.error(
                "--issue-operator-token needs --on-behalf-of naming the accountable human (an "
                "operator token is a break-glass credential, SY-DEC-028 (4).3)"
            )
        return issue_operator_token(
            Config.from_env(), args.issue_operator_token, args.ttl, args.on_behalf_of
        )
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
    sync_credentials(server)
    start_outbox_drain(server.connect)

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
