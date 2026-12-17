"""The Slack channel adapter (SY-DEC-042 Build entry 6), entry point `slack`.

Standard library HTTP only. An address value is `<team_id>/<user_id>`. `send` opens the user's
direct message and posts the content-free message there (CONTENT_FREE_TEXT, the workspace name,
every answer as a URL button to the console link); `edit` with a `Notification` fills it with the
item's content and the one-tap answers as action buttons, whose value names only the notification
id and the answer; `edit` with a `NotificationUpdate` closes it. `receive` verifies Slack's v0
request signature and reads a `block_actions` press.

Settings: `API_BASE` (default https://slack.com/api). Secrets: `bot_token`, `signing_secret`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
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
    NotificationItem,
    NotificationUpdate,
    SignatureRefused,
)

NAME = "slack"
DEFAULT_API_BASE = "https://slack.com/api"
# How far a request's timestamp may be from when it was received.
MAX_SKEW = dt.timedelta(minutes=5)
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_MICROSECOND = dt.timedelta(microseconds=1)
# The action_id prefix of this adapter's one-tap buttons; a URL button's is LINK_ACTION.
ANSWER_ACTION = "sortyard_answer_"
LINK_ACTION = "sortyard_link_"
# Slack errors after which the message or user is gone: trying again cannot deliver.
GONE = frozenset(
    {"message_not_found", "channel_not_found", "user_not_found", "account_inactive", "invalid_auth"}
)
# Slack errors after which trying again may deliver.
RETRIED = frozenset({"ratelimited", "rate_limited", "request_timeout", "fatal_error"})
TIMEOUT_SECONDS = 15
# Slack's identifier shapes: one user, one team, a one-to-one direct message channel.
USER_ID = re.compile(r"[UW][A-Z0-9]{2,}")
TEAM_ID = re.compile(r"[TE][A-Z0-9]{2,}")
DM_CHANNEL_ID = re.compile(r"D[A-Z0-9]{8,}")
# Block Kit limits: characters per section text, elements per actions block, blocks per message,
# characters per button label and value, characters of the fallback text.
SECTION_LIMIT = 3000
ACTIONS_LIMIT = 25
BLOCKS_LIMIT = 50
LABEL_LIMIT = 75
VALUE_LIMIT = 2000
TEXT_LIMIT = 40000


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


# Slack's mrkdwn markers. chat.update takes no `mrkdwn` switch (the vendored description), so the
# fallback `text` is escaped instead: each marker is fenced by zero-width spaces, which shows it as
# typed but leaves it no word boundary to open or close formatting (bold, italic, strike, code,
# quote) with, and splits every `:name:` (its opening `:`) so no emoji shortcode can form.
# Mentions and links (<!here>, <@U...>, <#C...>, <url|label>) need a raw `<`, which is always
# escaped; parse=none keeps Slack from linking a bare @name or #channel.
_MARKERS = frozenset("*_~`>:")
_FENCE = "\u200b"


def _literal(value: str) -> str:
    """`value` escaped as Slack's control characters, so mrkdwn shows it as written: no link,
    mention, emoji or formatting can come from it (the fallback `text`, sent with parse=none)."""
    out: list[str] = []
    for index, char in enumerate(value):
        if char == ":" and value[index + 1 : index + 2] in ("", "/", " ", "\n", "\t"):
            # Cannot open a `:name:` shortcode; left bare so a link's `https://` stays a link.
            out.append(char)
        elif char in _MARKERS:
            out.append(_FENCE + {">": "&gt;"}.get(char, char) + _FENCE)
        else:
            out.append({"&": "&amp;", "<": "&lt;"}.get(char, char))
    return "".join(out)


def _plain(value: str, limit: int = LABEL_LIMIT) -> dict[str, Any]:
    """A plain_text object: Slack renders it literally (no mrkdwn, links or mentions)."""
    return {"type": "plain_text", "text": value[:limit] or " ", "emoji": False}


def _sections(text: str) -> list[dict[str, Any]]:
    """`text` as plain_text sections of at most SECTION_LIMIT characters each; none dropped."""
    chunks = [text[i : i + SECTION_LIMIT] for i in range(0, len(text), SECTION_LIMIT)]
    return [{"type": "section", "text": _plain(c, SECTION_LIMIT)} for c in chunks]


def _truncated(text: str, room: int, link: str) -> str:
    """`text` cut to fit `room` sections, with a visible note naming where the rest is; `text`
    itself when it fits. Empty when not even the note fits."""
    if len(text) <= room * SECTION_LIMIT:
        return text
    note = f"\n[truncated: the full text is at {link}]"
    keep = room * SECTION_LIMIT - len(note)
    if keep <= 0:
        return ""
    return text[:keep] + note


def _rendered(
    text: str,
    buttons: list[dict[str, Any]],
    *,
    free: str = "",
    after: str = "",
    link: str = "",
) -> dict[str, Any]:
    """The message within Block Kit's limits: `text`, then the free text `free` (truncated with a
    visible note and `link` when it cannot fit), then `after`, each split into sections; buttons
    into actions blocks of at most ACTIONS_LIMIT. `text`, `after` and every button are never
    dropped: a message that cannot hold them raises DeliveryFailed instead of being cut."""
    actions = [
        {"type": "actions", "elements": buttons[i : i + ACTIONS_LIMIT]}
        for i in range(0, len(buttons), ACTIONS_LIMIT)
    ]
    head, tail = _sections(text), _sections(after)
    room = BLOCKS_LIMIT - len(actions) - len(head) - len(tail)
    if room < 0 or (not head and not tail and not free and room < 1):
        raise DeliveryFailed("slack: the notification does not fit one Slack message", False)
    shown_free = _truncated(free, room, link) if free else ""
    if free and not shown_free:
        raise DeliveryFailed("slack: the notification does not fit one Slack message", False)
    body = head + _sections(shown_free) + tail
    if not body:
        body = [{"type": "section", "text": _plain(" ", SECTION_LIMIT)}]
    blocks = body + actions
    text = "\n".join(part for part in (text, shown_free, after) if part)
    # Escaping grows a character to at most six ("&gt;" fenced), so cutting before escaping keeps
    # the fallback within TEXT_LIMIT without splitting an entity or a fence.
    return {"text": _literal(text[: TEXT_LIMIT // 6]), "blocks": blocks}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect: the bot token is never sent anywhere but API_BASE."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class SlackChannel:
    """The Slack adapter; constructed as `SlackChannel(settings, secret)`."""

    capabilities: ClassVar[ChannelCapabilities] = ChannelCapabilities(
        buttons=True, inbound=True, edit=True
    )

    def __init__(self, settings: Mapping[str, str], secret: Callable[[str], bytes]) -> None:
        self._api_base = settings.get("API_BASE", DEFAULT_API_BASE).rstrip("/")
        self._token = secret("bot_token").decode().strip()
        self._signing_secret = secret("signing_secret").strip()
        if not self._token:
            raise NotifyConfigError("the Slack bot_token secret is empty")
        if not self._signing_secret:
            raise NotifyConfigError("the Slack signing_secret secret is empty")

    # -- outbound ----------------------------------------------------------------------------

    def _call(self, method: str, params: Mapping[str, str]) -> dict[str, Any]:
        body = urllib.parse.urlencode(params).encode()
        request = urllib.request.Request(
            f"{self._api_base}/{method}",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            },
        )
        try:
            with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            retryable = error.code == 429 or error.code >= 500
            raise DeliveryFailed(f"slack {method}: HTTP {error.code}", retryable) from None
        except (OSError, http.client.HTTPException) as error:
            raise DeliveryFailed(f"slack {method}: {type(error).__name__}", True) from None
        try:
            answer = json.loads(raw)
        except ValueError:
            raise DeliveryFailed(f"slack {method}: response is not JSON", True) from None
        if not isinstance(answer, dict):
            raise DeliveryFailed(f"slack {method}: response is not an object", True)
        if answer.get("ok") is not True:
            error_name = str(answer.get("error", "unknown_error"))
            if self._token and self._token in error_name:
                error_name = "unknown_error"
            raise DeliveryFailed(f"slack {method}: {error_name}", error_name in RETRIED)
        return answer

    def _post(self, method: str, channel: str, ts: str | None, rendered: dict[str, Any]) -> Any:
        params = {
            "channel": channel,
            "text": rendered["text"],
            "blocks": json.dumps(rendered["blocks"]),
            "parse": "none",
        }
        if ts is not None:
            params["ts"] = ts
        return self._call(method, params)

    def send(self, address: Address, notification: Notification) -> DeliveryRef:
        user_id = self._user_id(address)
        opened = self._call("conversations.open", {"users": user_id})
        channel = opened.get("channel")
        channel_id = channel.get("id") if isinstance(channel, dict) else None
        if not isinstance(channel_id, str) or not DM_CHANNEL_ID.fullmatch(channel_id):
            raise DeliveryFailed("slack conversations.open: not a direct message channel", False)
        posted = self._post("chat.postMessage", channel_id, None, self._content_free(notification))
        ts = posted.get("ts")
        if not isinstance(ts, str) or not ts:
            raise DeliveryFailed("slack chat.postMessage: no ts", True)
        return DeliveryRef(NAME, f"{channel_id}/{ts}")

    def edit(self, ref: DeliveryRef, update: NotificationUpdate | Notification) -> None:
        channel, _, ts = ref.ref.partition("/")
        if ref.channel != NAME or not channel or not ts:
            raise DeliveryFailed("slack: not a Slack delivery reference", False)
        if isinstance(update, NotificationUpdate):
            rendered = self._closed(update)
        elif _empty(update):
            rendered = self._content_free(update)
        else:
            rendered = self._filled(update)
        self._post("chat.update", channel, ts, rendered)

    @staticmethod
    def _user_id(address: Address) -> str:
        team, _, user = address.value.partition("/")
        if address.channel != NAME or not TEAM_ID.fullmatch(team) or not USER_ID.fullmatch(user):
            raise DeliveryFailed("slack: address is not <team_id>/<user_id>", False)
        return user

    # -- rendering ---------------------------------------------------------------------------

    @staticmethod
    def _link_buttons(notification: Notification, answers: list[Any]) -> list[dict[str, Any]]:
        return [
            {
                "type": "button",
                "action_id": f"{LINK_ACTION}{index}",
                "text": _plain(option.label),
                "url": notification.link,
            }
            for index, option in answers
        ]

    def _content_free(self, notification: Notification) -> dict[str, Any]:
        workspace = notification.item.workspace if notification.item else ""
        text = f"{CONTENT_FREE_TEXT} ({workspace})" if workspace else CONTENT_FREE_TEXT
        buttons = self._link_buttons(notification, list(enumerate(notification.answers)))
        if not buttons:
            buttons = [
                {
                    "type": "button",
                    "action_id": f"{LINK_ACTION}open",
                    "text": _plain("Open Sortyard"),
                    "url": notification.link,
                }
            ]
        return _rendered(text, buttons)

    def _filled(self, notification: Notification) -> dict[str, Any]:
        item = notification.item or NotificationItem(workspace="")
        heading = " / ".join(part for part in (item.workspace, item.project) if part)
        lines = [item.title, heading]
        if item.state:
            lines.append(f"State: {item.state}")
        text = "\n".join(line for line in lines if line)
        buttons: list[dict[str, Any]] = []
        for index, option in enumerate(notification.answers):
            # The shortest JSON Slack accepts: no spaces, non-ASCII kept as written (Slack counts
            # characters; \\u escapes would only make a value that fits look too long).
            value = json.dumps(
                {"n": notification.id, "a": option.answer},
                separators=(",", ":"),
                ensure_ascii=False,
            )
            if option.mode == "one_tap" and len(value) <= VALUE_LIMIT:
                buttons.append(
                    {
                        "type": "button",
                        "action_id": f"{ANSWER_ACTION}{index}",
                        "text": _plain(option.label),
                        "value": value,
                    }
                )
            else:
                buttons.extend(self._link_buttons(notification, [(index, option)]))
        return _rendered(
            text,
            buttons,
            free=item.reason or "",
            after=notification.question or "",
            link=notification.link,
        )

    @staticmethod
    def _closed(update: NotificationUpdate) -> dict[str, Any]:
        return _rendered(f"{CLOSED_TEXT}: {update.link}", [])

    # -- inbound -----------------------------------------------------------------------------

    def receive(self, request: InboundRequest) -> Answer:
        self._verify(request)
        try:
            form = urllib.parse.parse_qs(request.body.decode(), strict_parsing=True)
            payload = json.loads(form["payload"][0])
        except (UnicodeDecodeError, ValueError, KeyError, IndexError):
            raise NotAnAnswer("not a Slack interaction payload") from None
        if not isinstance(payload, dict) or payload.get("type") != "block_actions":
            raise NotAnAnswer("not a block_actions interaction")
        team = payload.get("team")
        user = payload.get("user")
        team_id = team.get("id") if isinstance(team, dict) else None
        user_id = user.get("id") if isinstance(user, dict) else None
        trigger = payload.get("trigger_id")
        actions = payload.get("actions")
        if not (isinstance(team_id, str) and team_id and isinstance(user_id, str) and user_id):
            raise NotAnAnswer("the press names no team and user")
        if not isinstance(trigger, str) or not trigger:
            raise NotAnAnswer("the press carries no trigger_id")
        if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
            raise NotAnAnswer("not one button press")
        action = actions[0]
        action_id = action.get("action_id")
        if action.get("type") != "button" or not (
            isinstance(action_id, str) and action_id.startswith(ANSWER_ACTION)
        ):
            raise NotAnAnswer("not a press of a Sortyard answer button")
        try:
            value = json.loads(action.get("value", ""))
        except (TypeError, ValueError):
            raise NotAnAnswer("the button's value is not Sortyard's") from None
        if not isinstance(value, dict):
            raise NotAnAnswer("the button's value is not Sortyard's")
        notification_id, answer = value.get("n"), value.get("a")
        if not (isinstance(notification_id, str) and notification_id):
            raise NotAnAnswer("the button names no notification")
        if not (isinstance(answer, str) and answer):
            raise NotAnAnswer("the button names no answer")
        return Answer(
            notification_id=notification_id,
            answer=answer,
            address=Address(NAME, f"{team_id}/{user_id}"),
            interaction=trigger,
        )

    def _verify(self, request: InboundRequest) -> None:
        signature = _header(request.headers, "X-Slack-Signature")
        timestamp = _header(request.headers, "X-Slack-Request-Timestamp")
        if not signature:
            raise SignatureRefused("no X-Slack-Signature")
        if not timestamp or not timestamp.isascii() or not timestamp.isdigit():
            raise SignatureRefused("no valid X-Slack-Request-Timestamp")
        received = request.received_at
        if received.tzinfo is None:
            received = received.replace(tzinfo=dt.UTC)
        # Compared exactly, in whole microseconds: the receipt time keeps its fraction of a
        # second (never truncated), and a timestamp of any size is refused, never converted
        # to a date.
        if len(timestamp) > 12:
            raise SignatureRefused("timestamp outside five minutes")
        received_us = (received - _EPOCH) // _MICROSECOND
        if abs(received_us - int(timestamp) * 1_000_000) > MAX_SKEW // _MICROSECOND:
            raise SignatureRefused("timestamp outside five minutes")
        if not self._signing_secret:
            raise SignatureRefused("no signing secret")
        base = b"v0:" + timestamp.encode() + b":" + request.body
        expected = "v0=" + hmac.new(self._signing_secret, base, hashlib.sha256).hexdigest()
        if not signature.isascii() or not hmac.compare_digest(expected, signature):
            raise SignatureRefused("signature does not verify")


def _empty(notification: Notification) -> bool:
    """Whether a `fill` carries no content: it renders as the content-free message."""
    item = notification.item
    no_item = item is None or item == NotificationItem(workspace=item.workspace)
    return no_item and not notification.question


def factory(settings: Mapping[str, str], secret: Callable[[str], bytes]) -> SlackChannel:
    return SlackChannel(settings, secret)
