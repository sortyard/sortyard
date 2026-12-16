"""The strict fake Telegram Bot API (SY-DEC-042 Build entry 7), held to tests/contracts/telegram.

A real HTTP server on 127.0.0.1 the adapter reaches by its `API_BASE` setting. It holds callers
to the vendored contract:

- every call must be `POST /bot<token>/<method>` with the bot's token, a JSON body, and a method
  the contract documents; the body is validated against the method's schema, and every
  `callback_data` must be at most 64 bytes of UTF-8 (a violation is answered 400, as Telegram
  does, and recorded in `violations`, which the tests require empty);
- `sendMessage` makes a message in the chat, `editMessageText` changes a stored one (a message it
  never sent answers 400 "message to edit not found", an edit that changes nothing 400 "message
  is not modified") and keeps every version in `history`;
  without `reply_markup` the keyboard is removed;
- `fail_next(code, description)` makes the next call fail as Telegram would;
- `callback_update`, `start_update` and `text_update` build updates (validated against `Update`)
  and `deliver` makes the webhook request for one, with the secret header, a wrong one or none.

Every response is validated against the contract's response envelope too.
"""

from __future__ import annotations

import datetime as dt
import itertools
import json
import pathlib
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import jsonschema  # type: ignore[import-untyped]

from sortyard.notify.ports import InboundRequest

CONTRACT = json.loads(
    (pathlib.Path(__file__).parent / "contracts" / "telegram" / "schema.json").read_text()
)
CALLBACK_DATA_LIMIT = 64


def validate(pointer: str, value: Any) -> None:
    """Validate `value` against the contract's schema at JSON pointer `pointer` (`#/...`)."""
    schema = {**CONTRACT, "$ref": pointer}
    jsonschema.Draft202012Validator(schema).validate(value)


@dataclass
class Message:
    chat_id: int
    message_id: int
    text: str
    reply_markup: dict[str, Any] | None
    history: list[tuple[str, dict[str, Any] | None]] = field(default_factory=list)

    @property
    def buttons(self) -> list[dict[str, Any]]:
        if not self.reply_markup:
            return []
        return [b for row in self.reply_markup["inline_keyboard"] for b in row]

    @property
    def edited(self) -> bool:
        return len(self.history) > 1


class FakeTelegram:
    def __init__(self, token: str, webhook_secret: str) -> None:
        self.token = token
        self.webhook_secret = webhook_secret
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.violations: list[str] = []
        self.messages: dict[tuple[int, int], Message] = {}
        self._failures: list[tuple[int, str]] = []
        self._truncate_next = False
        self._ids = itertools.count(100)
        self._updates = itertools.count(5000)
        self._queries = itertools.count(1)
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                status, body = fake._handle(self.path, self.rfile.read(length))
                validate("#/response", body)
                raw = json.dumps(body).encode()
                truncate, fake._truncate_next = fake._truncate_next, False
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                # A truncated response: the connection ends before the body Content-Length names.
                self.wfile.write(raw[: len(raw) // 2] if truncate else raw)
                if truncate:
                    self.close_connection = True

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def api_base(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def fail_next(self, code: int, description: str, truncated: bool = False) -> None:
        """The next call fails with `code`; `truncated` cuts its response body short."""
        self._failures.append((code, description))
        self._truncate_next = truncated

    def chat(self, chat_id: int) -> list[Message]:
        return [m for (c, _), m in sorted(self.messages.items()) if c == chat_id]

    # The API.

    def _refuse(self, reason: str) -> tuple[int, dict[str, Any]]:
        self.violations.append(reason)
        return 400, {"ok": False, "error_code": 400, "description": f"Bad Request: {reason}"}

    def _handle(self, path: str, raw: bytes) -> tuple[int, dict[str, Any]]:
        with self._lock:
            prefix = f"/bot{self.token}/"
            if not path.startswith(prefix):
                return 401, {"ok": False, "error_code": 401, "description": "Unauthorized"}
            method = path[len(prefix) :]
            if method not in CONTRACT["methods"]:
                return 404, {"ok": False, "error_code": 404, "description": "Not Found"}
            try:
                params = json.loads(raw)
            except ValueError:
                return self._refuse("body is not JSON")
            self.calls.append((method, params))
            try:
                validate(f"#/methods/{method}", params)
            except jsonschema.ValidationError as error:
                return self._refuse(f"{method} off contract: {error.message}")
            for row in (params.get("reply_markup") or {}).get("inline_keyboard", []):
                for button in row:
                    data = button.get("callback_data")
                    if data is not None and len(data.encode()) > CALLBACK_DATA_LIMIT:
                        return self._refuse("BUTTON_DATA_INVALID")
            if self._failures:
                code, description = self._failures.pop(0)
                body: dict[str, Any] = {"ok": False, "error_code": code, "description": description}
                if code == 429:
                    body["parameters"] = {"retry_after": 3}
                return code, body
            if method == "sendMessage":
                return 200, {"ok": True, "result": self._send(params)}
            if method == "editMessageText":
                return self._edit(params)
            return 200, {"ok": True, "result": True}

    def _send(self, params: dict[str, Any]) -> dict[str, Any]:
        chat_id = int(params["chat_id"])
        message = Message(chat_id, next(self._ids), params["text"], params.get("reply_markup"))
        message.history.append((message.text, message.reply_markup))
        self.messages[(chat_id, message.message_id)] = message
        return self._wire(message)

    def _edit(self, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        key = (int(params["chat_id"]), int(params["message_id"]))
        message = self.messages.get(key)
        if message is None:
            return 400, {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: message to edit not found",
            }
        if params["text"] == message.text and params.get("reply_markup") == message.reply_markup:
            # As Telegram answers an edit that changes nothing.
            return 400, {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: message is not modified: specified new message"
                " content and reply markup are exactly the same as a current content and reply"
                " markup of the message",
            }
        message.text = params["text"]
        message.reply_markup = params.get("reply_markup")
        message.history.append((message.text, message.reply_markup))
        return 200, {"ok": True, "result": self._wire(message, edited=True)}

    def _wire(self, message: Message, edited: bool = False) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "message_id": message.message_id,
            "date": 1_800_000_000,
            "chat": {"id": message.chat_id, "type": "private", "first_name": "U"},
            "text": message.text,
        }
        if edited:
            wire["edit_date"] = 1_800_000_001
        if message.reply_markup:
            wire["reply_markup"] = message.reply_markup
        validate("#/$defs/Message", wire)
        return wire

    # Updates.

    def _user(self, user_id: int) -> dict[str, Any]:
        return {"id": user_id, "is_bot": False, "first_name": "U", "username": "someone"}

    def callback_update(
        self, message: Message, data: str, user_id: int, chat_type: str = "private"
    ) -> dict[str, Any]:
        """A new press of the button carrying `data` on `message`."""
        update = {
            "update_id": next(self._updates),
            "callback_query": {
                "id": f"cq{next(self._queries)}",
                "from": self._user(user_id),
                "chat_instance": "ci1",
                "data": data,
                "message": {
                    **self._wire(message),
                    "chat": {"id": message.chat_id, "type": chat_type, "title": "T"},
                },
            },
        }
        validate("#/$defs/Update", update)
        return update

    def text_update(self, text: str, user_id: int, chat_type: str = "private") -> dict[str, Any]:
        update = {
            "update_id": next(self._updates),
            "message": {
                "message_id": next(self._ids),
                "date": 1_800_000_000,
                "from": self._user(user_id),
                "chat": {"id": user_id, "type": chat_type, "first_name": "U"},
                "text": text,
            },
        }
        validate("#/$defs/Update", update)
        return update

    def deliver(self, update: dict[str, Any], secret: str | None = "right") -> InboundRequest:
        """The webhook request for `update`: `secret` "right" sends the configured header,
        None sends none, any other value sends that value."""
        headers = {"Content-Type": "application/json"}
        if secret is not None:
            value = self.webhook_secret if secret == "right" else secret
            headers["X-Telegram-Bot-Api-Secret-Token"] = value
        return InboundRequest(
            headers=headers,
            body=json.dumps(update).encode(),
            received_at=dt.datetime.now(dt.UTC),
        )
