"""The strict fake Slack Web API, held to tests/contracts/slack/ (the vendored fragment).

A real HTTP server on 127.0.0.1 (the adapter is pointed at it by its `API_BASE` setting), for
`conversations.open`, `chat.postMessage` and `chat.update`:

- Every request must be a form-encoded POST with `Authorization: Bearer <bot token>`; a
  parameter the fragment does not document for the method, or a missing required one, fails the
  test (`FakeSlackViolation`). `blocks` must be a JSON array of blocks whose buttons have
  unique `action_id`s and either a `url` or a `value` of at most 2000 characters.
- Every response it gives is first validated against the fragment's response schema.
- It keeps each message as Slack would show it (`shown`), so a test reads what a user sees.
- `fail_next(method, error=...)` answers the next call of that method `ok: false` with that
  error; `fail_next(method, status=429)` answers it with that HTTP status.
- `press(...)` builds the `InboundRequest` Slack would send for a click on a shown button:
  a `block_actions` payload (held to block_actions.schema.json), form-encoded, signed v0 with
  the test signing secret. Each press has a new `trigger_id`; resend `request` to replay one.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import itertools
import json
import pathlib
import threading
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import jsonschema  # type: ignore[import-untyped]

from sortyard.notify.ports import InboundRequest

CONTRACT = pathlib.Path(__file__).resolve().parent / "contracts" / "slack"
FRAGMENT = json.loads((CONTRACT / "fragment.json").read_text())
BLOCK_ACTIONS = json.loads((CONTRACT / "block_actions.schema.json").read_text())
RATE_LIMITED = json.loads((CONTRACT / "rate_limited.schema.json").read_text())
# Block Kit limits Slack enforces (docs.slack.dev/reference/block-kit/): the fake refuses past them.
SECTION_LIMIT, ACTIONS_LIMIT, BLOCKS_LIMIT, LABEL_LIMIT, VALUE_LIMIT = 3000, 25, 50, 75, 2000

BOT_TOKEN = "xoxb-test-0000000000-secret-bot-token"
SIGNING_SECRET = b"test-signing-secret-0123456789"
TEAM_ID = "T0SORTYARD"


class FakeSlackViolation(AssertionError):
    """A call the vendored description (or Slack) would not accept."""


def response_schema(method: str, code: str) -> dict[str, Any]:
    schema = dict(FRAGMENT["operations"][f"/{method}"]["responses"][code])
    schema["definitions"] = FRAGMENT["definitions"]
    return schema


def check_params(method: str, params: dict[str, str]) -> None:
    """Fails unless `params` are exactly documented form parameters of `method`."""
    operation = FRAGMENT["operations"].get(f"/{method}")
    if operation is None:
        raise FakeSlackViolation(f"{method} is not in the vendored description")
    documented = {p["name"]: p for p in operation["parameters"] if p["in"] == "formData"}
    for name in params:
        if name not in documented:
            raise FakeSlackViolation(f"{method}: undocumented parameter {name!r}")
    for name, parameter in documented.items():
        if parameter.get("required") and name not in params:
            raise FakeSlackViolation(f"{method}: missing required parameter {name!r}")


def response_headers(status: int) -> dict[str, str]:
    """The headers the fake answers with beside the body: Slack's rate-limit answer carries
    Retry-After, the seconds to wait (docs.slack.dev/apis/web-api/rate-limits)."""
    headers = {"Content-Type": "application/json"}
    if status == 429:
        headers["Retry-After"] = "30"
    return headers


def check_response_headers(method: str, status: int, headers: dict[str, str]) -> None:
    """Fails unless the headers of a `status` answer are documented ones: a 429 carries
    Retry-After as a non-negative whole number of seconds."""
    if status == 429:
        retry_after = {k.lower(): v for k, v in headers.items()}.get("retry-after")
        if retry_after is None or not retry_after.isascii() or not retry_after.isdigit():
            raise FakeSlackViolation(f"{method}: a 429 without a non-negative Retry-After")


def check_response(method: str, status: int, body: dict[str, Any]) -> None:
    """Fails unless `body` is a documented response of `method` with `status`: a 200 against
    the fragment's schemas, a 429 against Slack's documented rate-limit body; no other status."""
    if status == 429:
        jsonschema.Draft4Validator(RATE_LIMITED).validate(body)
        return
    if status != 200:
        raise FakeSlackViolation(f"{method}: HTTP {status} is not a documented response")
    code = "200" if body.get("ok") is True else "default"
    jsonschema.Draft4Validator(response_schema(method, code)).validate(body)
    if method == "conversations.open" and code == "200":
        # The fragment's `channel` is an `items` list, which constrains no object: hold the
        # channel to the documented direct-message shape explicitly.
        dm = dict(response_schema(method, code)["properties"]["channel"]["items"][1])
        dm["definitions"] = FRAGMENT["definitions"]
        jsonschema.Draft4Validator(dm).validate(body["channel"])


@dataclass
class Call:
    method: str
    params: dict[str, str]
    status: int
    response: dict[str, Any]
    authorization: str = ""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class FakeSlack:
    workspace_users: set[str] = field(default_factory=set)
    calls: list[Call] = field(default_factory=list)
    messages: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    _failures: dict[str, tuple[str | None, int]] = field(default_factory=dict)
    _counter: Any = field(default_factory=lambda: itertools.count(1))
    _server: ThreadingHTTPServer | None = None

    # -- the server --------------------------------------------------------------------------

    def start(self) -> str:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                status, body = fake.handle(self.path, dict(self.headers.items()), raw)
                data = json.dumps(body).encode()
                self.send_response(status)
                for name, value in response_headers(status).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._server.server_address[1]}/api"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def fail_next(self, method: str, error: str | None = None, status: int = 200) -> None:
        self._failures[method] = (error, status)

    def handle(self, path: str, headers: dict[str, str], raw: bytes) -> tuple[int, dict[str, Any]]:
        method = path.rsplit("/", 1)[-1]
        lower = {k.lower(): v for k, v in headers.items()}
        try:
            if not lower.get("content-type", "").startswith("application/x-www-form-urlencoded"):
                raise FakeSlackViolation(f"{method}: not form-encoded")
            params = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()}
            check_params(method, params)
        except FakeSlackViolation as violation:
            self.calls.append(Call(method, {}, 400, {"violation": str(violation)}))
            return 400, {"ok": False, "error": "invalid_arguments"}
        authorization = lower.get("authorization", "")
        try:
            status, body = self._answer(method, params, authorization)
        except FakeSlackViolation as violation:
            self.calls.append(Call(method, params, 400, {"violation": str(violation)}))
            return 400, {"ok": False, "error": "invalid_arguments"}
        check_response(method, status, body)
        headers = response_headers(status)
        check_response_headers(method, status, headers)
        self.calls.append(Call(method, params, status, body, authorization, headers))
        return status, body

    def _answer(
        self, method: str, params: dict[str, str], authorization: str
    ) -> tuple[int, dict[str, Any]]:
        if authorization != f"Bearer {BOT_TOKEN}":
            return 200, {"ok": False, "error": "invalid_auth"}
        if method in self._failures:
            error, status = self._failures.pop(method)
            if status != 200:
                return status, {"ok": False, "error": "ratelimited"}
            return 200, {"ok": False, "error": error}
        if method == "conversations.open":
            user = params.get("users", "")
            if user not in self.workspace_users:
                return 200, {"ok": False, "error": "user_not_found"}
            return 200, {"ok": True, "channel": {"id": self.dm_channel(user)}}
        channel = params["channel"]
        rendered = self._render(method, params)
        if method == "chat.postMessage":
            ts = f"{1765900000 + next(self._counter):010d}.000100"
            self.messages[(channel, ts)] = rendered
            message = {"type": "message", "text": rendered["text"], "ts": ts}
            return 200, {"ok": True, "channel": channel, "ts": ts, "message": message}
        ts = params["ts"]
        if (channel, ts) not in self.messages:
            return 200, {"ok": False, "error": "message_not_found"}
        self.messages[(channel, ts)] = rendered
        return 200, {
            "ok": True,
            "channel": channel,
            "ts": ts,
            "text": rendered["text"],
            "message": {"text": rendered["text"]},
        }

    @staticmethod
    def _render(method: str, params: dict[str, str]) -> dict[str, Any]:
        text = params.get("text", "")
        blocks = json.loads(params.get("blocks", "[]"))
        if not isinstance(blocks, list):
            raise FakeSlackViolation(f"{method}: blocks is not an array")
        seen: set[str] = set()
        if len(blocks) > BLOCKS_LIMIT:
            raise FakeSlackViolation(f"{method}: more than {BLOCKS_LIMIT} blocks")
        for block in blocks:
            if block.get("type") not in {"section", "actions"}:
                raise FakeSlackViolation(f"{method}: unexpected block {block.get('type')!r}")
            if block["type"] == "section" and len(block["text"]["text"]) > SECTION_LIMIT:
                raise FakeSlackViolation(f"{method}: section text over {SECTION_LIMIT}")
            if block["type"] == "actions" and len(block["elements"]) > ACTIONS_LIMIT:
                raise FakeSlackViolation(f"{method}: more than {ACTIONS_LIMIT} actions")
            for element in block.get("elements", []) if block["type"] == "actions" else []:
                if element.get("type") != "button":
                    raise FakeSlackViolation(f"{method}: not a button")
                action_id = element.get("action_id")
                if not action_id or action_id in seen:
                    raise FakeSlackViolation(f"{method}: missing or repeated action_id")
                seen.add(action_id)
                if ("url" in element) == ("value" in element):
                    raise FakeSlackViolation(f"{method}: a button needs a url or a value")
                if len(element["text"]["text"]) > LABEL_LIMIT:
                    raise FakeSlackViolation(f"{method}: button label too long")
                if len(element.get("value", "")) > VALUE_LIMIT:
                    raise FakeSlackViolation(f"{method}: button value too long")
        return {"text": text, "blocks": blocks}

    @staticmethod
    def dm_channel(user: str) -> str:
        return "D" + hashlib.sha256(user.encode()).hexdigest()[:10].upper()

    # -- what a user sees ----------------------------------------------------------------------

    def shown(self, channel: str, ts: str) -> dict[str, Any]:
        return self.messages[(channel, ts)]

    def shown_text(self, channel: str, ts: str) -> str:
        message = self.shown(channel, ts)
        parts = [message["text"]]
        for block in message["blocks"]:
            if "text" in block:
                parts.append(block["text"]["text"])
            for element in block.get("elements", []):
                parts.append(element["text"]["text"])
        return "\n".join(parts)

    def buttons(self, channel: str, ts: str) -> list[dict[str, Any]]:
        return [
            element
            for block in self.shown(channel, ts)["blocks"]
            if block["type"] == "actions"
            for element in block["elements"]
        ]

    # -- a click -------------------------------------------------------------------------------

    def press(
        self,
        channel: str,
        ts: str,
        action_id: str,
        user: str,
        *,
        team: str = TEAM_ID,
        at: dt.datetime | None = None,
        signing_secret: bytes = SIGNING_SECRET,
        value: str | None = None,
        kind: str = "block_actions",
    ) -> InboundRequest:
        element = next(b for b in self.buttons(channel, ts) if b["action_id"] == action_id)
        action: dict[str, Any] = {
            "type": "button",
            "action_id": action_id,
            "block_id": "b1",
            "action_ts": f"{1765900000 + next(self._counter)}.000200",
            "text": element["text"],
        }
        if value is not None:
            action["value"] = value
        elif "value" in element:
            action["value"] = element["value"]
        payload = {
            "type": kind,
            "team": {"id": team, "domain": "sortyard"},
            "user": {"id": user, "username": user, "team_id": team},
            "api_app_id": "A0SORTYARD",
            "token": "verification-token-unused",
            "trigger_id": f"{next(self._counter)}.{hashlib.sha1(user.encode()).hexdigest()[:12]}",
            "container": {"type": "message", "message_ts": ts, "channel_id": channel},
            "channel": {"id": channel},
            "actions": [action],
        }
        if kind == "block_actions":
            jsonschema.Draft7Validator(BLOCK_ACTIONS).validate(payload)
        body = urllib.parse.urlencode({"payload": json.dumps(payload)}).encode()
        return self.signed(body, at=at, signing_secret=signing_secret)

    @staticmethod
    def signed(
        body: bytes, *, at: dt.datetime | None = None, signing_secret: bytes = SIGNING_SECRET
    ) -> InboundRequest:
        when = at or dt.datetime.now(dt.UTC)
        timestamp = str(int(when.timestamp()))
        base = b"v0:" + timestamp.encode() + b":" + body
        signature = "v0=" + hmac.new(signing_secret, base, hashlib.sha256).hexdigest()
        return InboundRequest(
            headers={
                "X-Slack-Request-Timestamp": timestamp,
                "X-Slack-Signature": signature,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            body=body,
            received_at=dt.datetime.now(dt.UTC),
        )
