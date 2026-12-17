"""The inbound endpoint of `sortyard-notify` (SY-DEC-042 (5), Build entry 3, second slice).

`POST /notify/<channel>` is served only for a loaded, enabled adapter whose
`capabilities.inbound` is true (any other channel is 404). The request is handed to the
adapter's `receive` as an `InboundRequest` (the exact body bytes, so it can verify the vendor's
signature) and only a verified `Answer` is ever submitted (`submitNotificationAnswer`):

- `SignatureRefused` is answered 401 and nothing is submitted;
- `NotAnAnswer` (a verified request that is not a press) is answered 200, nothing submitted;
- an `Answer` is submitted once; the API's 200 is answered 200, and so is a refusal of the
  answer itself (404, 409, 422, and 403 `wrong_address`: sending it again changes nothing).
  Anything else (no answer from the API, a truncated one, 5xx, a refused redirect, 401 or any
  other 403 for the notifier's own credential, 400, 429) means the answer was not stored: it is
  502, so the vendor retries the same interaction, which the API answers with its stored
  result once it is stored.

The channel's endpoint is resolved before a byte of the body is read (any other channel is 404
unread). The body is read only with a valid `Content-Length` (digits, at most `MAX_BODY`; no
`Transfer-Encoding`), whole: else 411, 400, 413 or 408, and nothing is handed to the adapter.
Reading the request line, headers and body of a connection has one absolute deadline,
`READ_SECONDS` from accept (not a timeout per socket read): a client that trickles bytes is cut
off at it, a stalled body answered 408, stalled headers dropped unanswered.

`GET /healthz` answers 200.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import logging
import re
import socket
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from sortyard.notify.dispatcher import ApiError, NotifierApi
from sortyard.notify.loader import Channels
from sortyard.notify.ports import InboundRequest, NotAnAnswer, NotifyChannel, SignatureRefused

log = logging.getLogger("sortyard.notify.inbound")

PATH = re.compile(r"/notify/([a-z][a-z0-9]*)")
MAX_BODY = 1 << 20
#: The one deadline, from accept, of reading a connection's request line, headers and body.
READ_SECONDS = 10.0
#: The socket timeout of each write of an answer.
WRITE_SECONDS = 10.0
#: The API's refusals of the answer itself: final, so acknowledged to the vendor.
FINAL_REFUSALS = frozenset({404, 409, 422})
FINAL_FORBIDDEN = frozenset({"wrong_address"})


def inbound_adapter(channels: Channels, name: str) -> NotifyChannel | None:
    """The adapter `/notify/<name>` is served for, or None (no endpoint)."""
    adapter = channels.enabled.get(name)
    if adapter is None or not adapter.capabilities.inbound:
        return None
    return adapter


def handle(
    channels: Channels,
    api: NotifierApi,
    name: str,
    headers: Mapping[str, str],
    body: bytes,
) -> tuple[int, dict[str, Any]]:
    """One inbound request for channel `name`: the status and body to answer."""
    adapter = inbound_adapter(channels, name)
    if adapter is None:
        return 404, {"detail": "no inbound endpoint for this channel"}
    request = InboundRequest(dict(headers), body, dt.datetime.now(dt.UTC))
    try:
        answer = adapter.receive(request)
    except SignatureRefused as refused:
        log.warning("inbound %s: signature refused (%s)", name, refused.reason)
        return 401, {"detail": "signature refused"}
    except NotAnAnswer:
        return 200, {"detail": "not an answer; nothing submitted"}
    try:
        status, reply = api.submit_answer(answer)
    except ApiError as error:
        log.warning("inbound %s: the answer was not submitted: %s", name, error)
        return 502, {"detail": "the answer could not be submitted"}
    if status == 200:
        return 200, {"detail": "answer submitted"}
    reason = (reply or {}).get("reason_code") if isinstance(reply, dict) else None
    if status in FINAL_REFUSALS or (status == 403 and reason in FINAL_FORBIDDEN):
        log.warning("inbound %s: the API refused the answer (%s): %s", name, status, reply)
        return 200, {"detail": "answer refused"}
    log.warning("inbound %s: the answer was not stored (%s): %s", name, status, reply)
    return 502, {"detail": "the answer could not be submitted"}


class _DeadlineReader(io.RawIOBase):
    """The connection's reads, every one under the same absolute deadline: each socket read
    waits only for what is left of it, and none begins once it has passed, so partial progress
    never buys a client more time."""

    def __init__(self, sock: socket.socket, deadline: float, write_timeout: float) -> None:
        super().__init__()
        self._sock, self._deadline, self._write_timeout = sock, deadline, write_timeout

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("the request did not arrive in time")
        self._sock.settimeout(left)
        try:
            return self._sock.recv_into(buffer)
        finally:
            self._sock.settimeout(self._write_timeout)


class _Handler(BaseHTTPRequestHandler):
    channels: Channels
    api: NotifierApi
    #: The socket timeout StreamRequestHandler sets on the connection: here only its writes'.
    timeout = WRITE_SECONDS
    #: Reading the request has this long from accept, in all (see `_DeadlineReader`).
    read_seconds = READ_SECONDS

    def setup(self) -> None:
        deadline = time.monotonic() + self.read_seconds
        super().setup()
        # The buffered file StreamRequestHandler made is closed (it holds the socket open).
        self.rfile.close()
        self.rfile = io.BufferedReader(_DeadlineReader(self.connection, deadline, self.timeout))

    def _answer(self, status: int, payload: Mapping[str, Any]) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/healthz":
            self._answer(200, {"status": "ok"})
        else:
            self._answer(404, {"detail": "not found"})

    def _refuse(self, status: int, detail: str) -> None:
        # The body was not read: the connection is not reused.
        self.close_connection = True
        with contextlib.suppress(OSError):  # the client is gone or stalled
            self._answer(status, {"detail": detail})

    def _body(self) -> bytes | None:
        """The whole body, read under the deadline, or None having answered why not."""
        if self.headers.get("Transfer-Encoding") is not None:
            self._refuse(411, "a Content-Length is required")
            return None
        lengths = self.headers.get_all("Content-Length") or []
        if not lengths:
            self._refuse(411, "a Content-Length is required")
            return None
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,9}", lengths[0].strip()):
            self._refuse(400, "bad Content-Length")
            return None
        length = int(lengths[0].strip())
        if length > MAX_BODY:
            self._refuse(413, "the body is too large")
            return None
        try:
            body = self.rfile.read(length)
        except TimeoutError:
            self._refuse(408, "the body did not arrive in time")
            return None
        if len(body) != length:
            self._refuse(400, "the body is shorter than its Content-Length")
            return None
        return body

    def do_POST(self) -> None:
        matched = PATH.fullmatch(self.path.split("?", 1)[0])
        name = matched.group(1) if matched else None
        if name is None or inbound_adapter(self.channels, name) is None:
            self._refuse(404, "no inbound endpoint for this channel")
            return
        body = self._body()
        if body is None:
            return
        status, payload = handle(self.channels, self.api, name, dict(self.headers.items()), body)
        self._answer(status, payload)

    def log_message(self, format: str, *args: Any) -> None:
        return


def server(channels: Channels, api: NotifierApi, host: str, port: int) -> ThreadingHTTPServer:
    """The HTTP server of `/healthz` and `/notify/<channel>`, bound but not yet serving."""
    handler = type("Handler", (_Handler,), {"channels": channels, "api": api})
    return ThreadingHTTPServer((host, port), handler)


def serve_in_background(made: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(
        target=made.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return thread
