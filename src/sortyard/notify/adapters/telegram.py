"""The Telegram channel adapter (SY-DEC-042 Build entry 7), entry point `telegram`.

Standard library HTTP only (no vendor SDK). Settings: `API_BASE` (default
https://api.telegram.org). Secrets: `bot_token` and `webhook_secret`. An address's value is the
user's numeric Telegram id (a username never is one).

- `send` calls `sendMessage` with only the content-free message: `CONTENT_FREE_TEXT`, the
  workspace name, and every answer as a URL button to the console link ((2).5). The ref is
  `"<chat_id>/<message_id>"`.
- `edit(ref, notification)` (the `fill`) calls `editMessageText` with the item's content and an
  inline keyboard: one-tap answers carry `callback_data` `"<notification id>:<index>"` (the
  answer's index in `Notification.answers`; at most 64 bytes, refused before any call when
  longer), console answers are URL buttons.
- `edit(ref, update)` calls `editMessageText` to `CLOSED_TEXT` and the link without
  `reply_markup`, so one call changes the text and removes the keyboard. Telegram's "message is
  not modified" to an `editMessageText` means the message already shows what was asked: success.
- `receive` checks `X-Telegram-Bot-Api-Secret-Token` against `webhook_secret` with
  `hmac.compare_digest`. A private chat's callback query is an `Answer` (interaction =
  `callback_query.id`, and `answer` the decoded index as a decimal string, which the answer API
  resolves against the notification's stored answers: the adapter holds no state); a private
  `/start <notification id>` message is a `confirm` (interaction = `update_id`); anything else
  is `NotAnAnswer`.
"""

from __future__ import annotations

import hmac
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any, ClassVar

from sortyard.notify.loader import NotifyConfigError
from sortyard.notify.ports import (
    CLOSED_TEXT,
    CONTENT_FREE_TEXT,
    Address,
    Answer,
    ChannelCapabilities,
    DeliveryFailed,
    DeliveryRef,
    InboundRequest,
    NotAnAnswer,
    Notification,
    NotificationUpdate,
    SecretReader,
    SignatureRefused,
)

CHANNEL = "telegram"
DEFAULT_API_BASE = "https://api.telegram.org"
SECRET_HEADER = "x-telegram-bot-api-secret-token"
CALLBACK_DATA_LIMIT = 64
SEPARATOR = ":"
TIMEOUT_SECONDS = 15.0
# Errors no retry can mend: the message or chat is gone, or the user blocked the bot.
PERMANENT_DESCRIPTIONS = (
    "message to edit not found",
    "chat not found",
    "bot was blocked by the user",
)
# The one answer to editMessageText that means it already shows what was asked (a repeated close).
NOT_MODIFIED = "message is not modified"
_START = re.compile(r"/start(?:@\w+)? ([0-9a-f]{32})")
_REF = re.compile(r"(-?[0-9]+)/([0-9]+)")
_CALLBACK = re.compile(r"([0-9a-f]{32}):(0|[1-9][0-9]{0,2})")


def callback_data(notification_id: str, index: int) -> str:
    """The `callback_data` of a one-tap answer's button: the notification id and the index."""
    return f"{notification_id}{SEPARATOR}{index}"


def _api_base(value: str) -> str:
    """The validated `API_BASE`: an absolute http(s) URL with a host and nothing after the path.
    Checked before any token is joined to it, so no error about it can carry the token."""
    base = value.strip().rstrip("/")
    try:
        parts = urllib.parse.urlsplit(base)
        valid = (
            parts.scheme in ("https", "http")
            and bool(parts.hostname)
            and not parts.query
            and not parts.fragment
            and not any(c.isspace() or ord(c) < 32 for c in base)
        )
    except ValueError:
        valid = False
    if not valid:
        raise NotifyConfigError("Telegram API_BASE must be an absolute http(s) URL with a host")
    return base


class TelegramChannel:
    capabilities: ClassVar[ChannelCapabilities] = ChannelCapabilities(
        buttons=True, inbound=True, edit=True
    )

    def __init__(self, settings: Mapping[str, str], secret: SecretReader) -> None:
        self._api_base = _api_base(settings.get("API_BASE", DEFAULT_API_BASE))
        self._secret = secret

    # Outbound.

    def send(self, address: Address, notification: Notification) -> DeliveryRef:
        if not re.fullmatch(r"-?[0-9]+", address.value):
            raise DeliveryFailed("a Telegram address is a numeric user id", retryable=False)
        workspace = notification.item.workspace if notification.item else ""
        text = CONTENT_FREE_TEXT + (f"\nWorkspace: {workspace}" if workspace else "")
        keyboard = [
            [{"text": option.label, "url": notification.link}] for option in notification.answers
        ] or [[{"text": "Open Sortyard", "url": notification.link}]]
        result = self._call(
            "sendMessage",
            {
                "chat_id": int(address.value),
                "text": text,
                "reply_markup": {"inline_keyboard": keyboard},
            },
        )
        try:
            chat_id = int(result["chat"]["id"])
            message_id = int(result["message_id"])
        except (KeyError, TypeError, ValueError) as error:
            raise DeliveryFailed(
                "sendMessage answered without a message", retryable=False
            ) from error
        return DeliveryRef(CHANNEL, f"{chat_id}/{message_id}")

    def edit(self, ref: DeliveryRef, update: NotificationUpdate | Notification) -> None:
        match = _REF.fullmatch(ref.ref) if ref.channel == CHANNEL else None
        if match is None:
            raise DeliveryFailed("not a Telegram delivery ref", retryable=False)
        target: dict[str, Any] = {"chat_id": int(match[1]), "message_id": int(match[2])}
        if isinstance(update, NotificationUpdate):
            # No reply_markup: the one call changes the text and removes the keyboard.
            self._call("editMessageText", {**target, "text": f"{CLOSED_TEXT}\n{update.link}"})
            return
        keyboard = self._fill_keyboard(update)
        self._call(
            "editMessageText",
            {**target, "text": _content(update), "reply_markup": {"inline_keyboard": keyboard}},
        )

    def _fill_keyboard(self, notification: Notification) -> list[list[dict[str, str]]]:
        rows: list[list[dict[str, str]]] = []
        for index, option in enumerate(notification.answers):
            if option.mode == "one_tap":
                data = callback_data(notification.id, index)
                if len(data.encode()) > CALLBACK_DATA_LIMIT:
                    raise DeliveryFailed(
                        f"answer {index}'s callback_data would be {len(data.encode())} bytes,"
                        f" past Telegram's {CALLBACK_DATA_LIMIT}",
                        retryable=False,
                    )
                rows.append([{"text": option.label, "callback_data": data}])
            else:
                rows.append([{"text": option.label, "url": notification.link}])
        rows.append([{"text": "Open Sortyard", "url": notification.link}])
        return rows

    def _call(self, method: str, params: Mapping[str, Any]) -> Any:
        try:
            token = self._secret("bot_token").decode("ascii")
        except UnicodeDecodeError:
            raise DeliveryFailed("the Telegram bot token is not ASCII", retryable=False) from None
        # Every error between here and the response is reported by its class alone, never its
        # text and never chained: the URL, and so the token, may be in it.
        try:
            request = urllib.request.Request(
                f"{self._api_base}/bot{token}/{method}",
                data=json.dumps(params).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        except ValueError as error:
            raise DeliveryFailed(
                f"{method}: the Telegram request URL is invalid ({type(error).__name__})",
                retryable=False,
            ) from None
        status: int | None = None
        try:
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                    status = response.status
                    raw = response.read()
            except urllib.error.HTTPError as error:
                status = error.code
                raw = error.read()
        except (OSError, ValueError, http.client.HTTPException) as error:
            # An unreadable or cut-short body keeps the status it came with for classification.
            if status is None or status == 200:
                raise DeliveryFailed(
                    f"{method}: Telegram could not be reached ({type(error).__name__})",
                    retryable=True,
                ) from None
            raw = b""
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if status == 200 and body.get("ok") is True:
            return body.get("result")
        description = str(body.get("description") or f"HTTP {status}").replace(token, "<token>")
        code = body.get("error_code", status)
        code = code if isinstance(code, int) else status
        lowered = description.lower()
        if method == "editMessageText" and NOT_MODIFIED in lowered:
            return None
        if any(text in lowered for text in PERMANENT_DESCRIPTIONS):
            retryable = False
        else:
            retryable = code == 429 or code >= 500
        raise DeliveryFailed(f"{method}: {code} {description}", retryable=retryable)

    # Inbound.

    def receive(self, request: InboundRequest) -> Answer:
        headers = {name.lower(): value for name, value in request.headers.items()}
        expected = self._secret("webhook_secret")
        given = headers.get(SECRET_HEADER, "")
        try:
            given_bytes = given.encode("ascii")
        except UnicodeEncodeError:
            raise SignatureRefused("the webhook secret header is not ASCII") from None
        if not given_bytes or not hmac.compare_digest(given_bytes, expected):
            raise SignatureRefused("the webhook secret header is missing or wrong")
        try:
            update = json.loads(request.body)
        except ValueError:
            raise NotAnAnswer("not a JSON update") from None
        if not isinstance(update, dict):
            raise NotAnAnswer("not an update")
        query = update.get("callback_query")
        if isinstance(query, dict):
            return _callback_answer(query)
        message = update.get("message")
        update_id = update.get("update_id")
        if isinstance(message, dict) and isinstance(update_id, int):
            return _start_answer(message, update_id)
        raise NotAnAnswer("an update that is neither a press nor a /start bind")


def _content(notification: Notification) -> str:
    item = notification.item
    lines: list[str] = []
    if item is not None:
        lines.append(f"Workspace: {item.workspace}")
        if item.project or item.item_id:
            lines.append(f"Item: {item.project}/{item.item_id}".rstrip("/"))
        if item.title:
            lines.append(item.title)
        if item.state:
            lines.append(f"State: {item.state}")
        if item.reason:
            lines.append(item.reason)
    if notification.question:
        lines.append(notification.question)
    lines.append(notification.link)
    return "\n".join(lines)


def _private_sender(message: Any, sender: Any) -> int:
    chat = message.get("chat") if isinstance(message, dict) else None
    if not isinstance(chat, dict) or chat.get("type") != "private":
        raise NotAnAnswer("not from a private chat")
    user_id = sender.get("id") if isinstance(sender, dict) else None
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        raise NotAnAnswer("no numeric sender id")
    return user_id


def _callback_answer(query: dict[str, Any]) -> Answer:
    user_id = _private_sender(query.get("message"), query.get("from"))
    interaction, data = query.get("id"), query.get("data")
    if not isinstance(interaction, str) or not interaction or not isinstance(data, str):
        raise NotAnAnswer("a callback query without an id or data")
    match = _CALLBACK.fullmatch(data)
    if match is None:
        raise NotAnAnswer("callback data this adapter did not write")
    return Answer(
        notification_id=match[1],
        answer=match[2],
        address=Address(CHANNEL, str(user_id)),
        interaction=interaction,
    )


def _start_answer(message: dict[str, Any], update_id: int) -> Answer:
    user_id = _private_sender(message, message.get("from"))
    text = message.get("text")
    match = _START.fullmatch(text.strip()) if isinstance(text, str) else None
    if match is None:
        raise NotAnAnswer("a message that is not /start <notification id>")
    return Answer(
        notification_id=match[1],
        answer="confirm",
        address=Address(CHANNEL, str(user_id)),
        interaction=str(update_id),
    )
