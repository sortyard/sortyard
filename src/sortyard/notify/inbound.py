"""The inbound endpoint of `sortyard-notify` (SY-DEC-042 (5), Build entry 3, second slice).

`POST /notify/<channel>` is served only for a loaded, enabled adapter whose
`capabilities.inbound` is true (any other channel is 404). The request is handed to the
adapter's `receive` as an `InboundRequest` (the exact body bytes, so it can verify the vendor's
signature) and only a verified `Answer` is ever submitted (`submitNotificationAnswer`):

- `SignatureRefused` is answered 401 and nothing is submitted;
- `NotAnAnswer` (a verified request that is not a press) is answered 200, nothing submitted;
- an `Answer` is submitted once; the API's 200 is answered 200, a refusal (4xx) is answered 200
  (the vendor gains nothing by sending it again), and no answer from the API is 502, so the
  vendor retries the same interaction, which the API answers with its stored result.

`GET /healthz` answers 200.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from sortyard.notify.dispatcher import ApiError, NotifierApi
from sortyard.notify.loader import Channels
from sortyard.notify.ports import InboundRequest, NotAnAnswer, NotifyChannel, SignatureRefused

log = logging.getLogger("sortyard.notify.inbound")

PATH = re.compile(r"/notify/([a-z][a-z0-9]*)")
MAX_BODY = 1 << 20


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
    if status >= 500:
        return 502, {"detail": "the answer could not be submitted"}
    if status != 200:
        log.warning("inbound %s: the API refused the answer (%s): %s", name, status, reply)
    return 200, {"detail": "answer submitted" if status == 200 else "answer refused"}


class _Handler(BaseHTTPRequestHandler):
    channels: Channels
    api: NotifierApi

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

    def do_POST(self) -> None:
        matched = PATH.fullmatch(self.path.split("?", 1)[0])
        length = int(self.headers.get("Content-Length") or 0)
        if not matched or length > MAX_BODY:
            self._answer(404 if not matched else 413, {"detail": "not found"})
            return
        body = self.rfile.read(length)
        status, payload = handle(
            self.channels, self.api, matched.group(1), dict(self.headers.items()), body
        )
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
