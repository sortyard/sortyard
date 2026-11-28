"""A strict fake of a product's web site, served over real HTTP, for the release prober.

The prober's port (`sortyard.release.web.HttpSite`) talks HTTP/1.1 to it as it would to
walwarden.com or a Container Apps label URL. The fake answers what a site answers: the page at
a path, with its status and headers, and 404 for a path it does not have. What it holds the
client to is the port's contract (`sortyard/release/web.py`): a probe only reads. A request that
is not a GET, carries a body or credentials, or lacks the prober's `User-Agent` and
`Cache-Control: no-cache` is answered 405 or as usual and kept in `violations`; `verify()` fails
on any of them, and the tests call it when they are done.

Four misbehaviours stand in for a target that does not answer: `delay` (an answer slower than
the client's timeout), `garbage` (a reply that is not HTTP), `short_by` (a body cut short of its
`Content-Length`, the connection then closed), and a port nobody listens on (`closed_port`).

`snapshot(site, edge=...)` serves what walwarden's sites served on 2026-11-28, vendored in
`tests/contracts/walwarden/` (its README says how it was taken).
"""

from __future__ import annotations

import json
import pathlib
import socket
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sortyard.release.web import USER_AGENT

SNAPSHOT = pathlib.Path(__file__).parent / "contracts" / "walwarden"


@dataclass
class Page:
    body: str = ""
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class FakeSite:
    pages: dict[str, Page] = field(default_factory=dict)
    # Seconds to wait before answering; longer than the client's timeout means no answer.
    delay: float = 0.0
    # Reply with bytes that are not HTTP.
    garbage: bool = False
    # Declare the whole body's Content-Length, send this many bytes fewer and close.
    short_by: int = 0
    requests: list[tuple[str, str]] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)

    def verify(self) -> None:
        assert self.violations == [], self.violations


def snapshot(site: str, *, edge: bool, commit: str | None = None) -> FakeSite:
    """walwarden's `site` (web or docs) as it answered on 2026-11-28: through Cloudflare at its
    public host (`edge`), or as a bare Container Apps origin (no edge headers).

    With `commit`, it also serves `/commit.txt` holding that sha, as WALWARDEN-248 will have both
    sites do; walwarden does not serve it yet, so the snapshot has no such file."""
    manifest = json.loads((SNAPSHOT / "manifest.json").read_text())
    pages: dict[str, Page] = {}
    for entry in manifest[site]:
        headers = {"Content-Type": entry["content_type"]}
        if edge:
            headers |= {"Server": "cloudflare", "CF-RAY": entry["cf_ray"]}
        body = (SNAPSHOT / site / entry["file"]).read_text()
        pages[entry["path"]] = Page(body, 200, headers)
    if commit is not None:
        pages["/commit.txt"] = Page(f"{commit}\n", 200, {"Content-Type": "text/plain"})
    return FakeSite(pages)


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _send(self, page: Page) -> None:
        raw = page.body.encode()
        self.send_response(page.status)
        for name, value in page.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        short_by = self.server.fake.short_by
        if short_by:
            self.wfile.write(raw[: max(len(raw) - short_by, 0)])
            self.wfile.flush()
            self.close_connection = True
            return
        self.wfile.write(raw)

    def _refuse(self) -> None:
        fake = self.server.fake
        fake.requests.append((self.command, self.path))
        fake.violations.append(f"{self.command} {self.path}: a probe only sends GET")
        self._send(Page("method not allowed", 405))

    do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _refuse

    def do_GET(self) -> None:
        fake = self.server.fake
        fake.requests.append(("GET", self.path))
        said = {name.lower(): value for name, value in self.headers.items()}
        where = f"GET {self.path}"
        if said.get("user-agent") != USER_AGENT:
            fake.violations.append(f"{where}: User-Agent is {said.get('user-agent')!r}")
        if said.get("cache-control") != "no-cache":
            fake.violations.append(f"{where}: no Cache-Control: no-cache")
        if said.get("content-length", "0") != "0" or "transfer-encoding" in said:
            fake.violations.append(f"{where}: a probe sends no body")
        for credential in ("authorization", "cookie"):
            if credential in said:
                fake.violations.append(f"{where}: a probe sends no {credential}")
        if fake.delay:
            time.sleep(fake.delay)
        if fake.garbage:
            self.wfile.write(b"this is not HTTP\r\n\r\n")
            self.close_connection = True
            return
        self._send(
            fake.pages.get(self.path, Page("not found", 404, {"Content-Type": "text/plain"}))
        )


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    fake: FakeSite


@contextmanager
def serving(fake: FakeSite) -> Iterator[str]:
    """The fake on a local port; yields its base URL."""
    server = _Server(("127.0.0.1", 0), _Handler)
    server.fake = fake
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@contextmanager
def sites(fakes: Mapping[str, FakeSite]) -> Iterator[dict[str, str]]:
    """Several fakes at once, by site name; yields their base URLs."""
    with ExitStack() as stack:
        yield {name: stack.enter_context(serving(fake)) for name, fake in fakes.items()}


def closed_port() -> str:
    """A base URL on which nothing listens."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"
