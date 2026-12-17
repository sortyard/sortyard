"""The strict fake channel adapter (SY-DEC-042 (6).3), for the dispatcher's and API's tests.

It implements `sortyard.notify.ports.NotifyChannel` and holds its callers to the port:

- Its `capabilities` are what it was configured with (`FakeChannel.configured(...)` makes a
  class with others), and it holds to them: `receive` without `inbound` raises
  `NotInteractive`; `edit` without `edit` is refused.
- `send` fails the test (`FakeChannelViolation`, an `AssertionError`) when the notification
  carries item content (anything of `item` but its workspace, or a question: content arrives
  only by a `fill` edit, (2).5), or when an item notification goes to an address the test
  marked `pending`, `failing` or `revoked`, or never marked; a `bind` notification may go to a
  `pending` address.
- An item `send` shows every answer as a `console` button (a link), whatever its mode: the
  first message carries no one-tap button ((2).5). A one-tap answer on a channel without
  `buttons` or `inbound` fails the test, in a `send` and in a `fill`.
- `edit` is refused for a `DeliveryRef` it did not return from `send`, and for an update whose
  rendering would show a button (`render_update` is the rendering; a test may replace it). A
  `fill` (a `Notification` given to `edit`) is refused on a channel without `inbound`: content
  is filled only on a channel with `inbound` and `edit` ((1).1, (2).5); a `fill` of a `bind`
  notification is refused too.
- `receive` builds an `Answer` only from a request carrying its test signature (an
  HMAC-SHA256 of the body under its `signing` secret, in `X-Fake-Signature`, as 64 lower-case
  hex digits), else `SignatureRefused` (a missing, malformed or non-ASCII signature included);
  a signed body that is not a JSON press whose `notification_id`, `answer`, `user` and
  `interaction` are all nonempty strings raises `NotAnAnswer`, never an `Answer` with a
  made-up field. `press` makes such a request, a new press each time unless an `interaction`
  is given to replay one.
- Every applied `send` and `edit` is recorded in `log`, in order, with the message as it is
  then shown; `fail_next` makes the next send or edit fail retryably, permanently, or
  ambiguously (the message is recorded, then `VendorTimeout` raised: not a `DeliveryFailed`, so
  the caller cannot tell whether the vendor delivered).

Registered for tests under the group `sortyard.notify_channels` by `install` (it patches
`importlib.metadata.entry_points`, as tests/test_auth_adapter.py does for auth providers); it is
never an entry point of the installed distribution.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import hmac
import itertools
import json
import re
import uuid
from collections.abc import Callable, Mapping
from importlib import metadata
from typing import Any, ClassVar, Literal

from sortyard.notify.loader import GROUP
from sortyard.notify.ports import (
    CLOSED_TEXT,
    CONTENT_FREE_TEXT,
    Address,
    Answer,
    AnswerOption,
    ChannelCapabilities,
    DeliveryFailed,
    DeliveryRef,
    InboundRequest,
    NotAnAnswer,
    Notification,
    NotificationUpdate,
    NotInteractive,
    SignatureRefused,
)

SIGNATURE_HEADER = "X-Fake-Signature"
SIGNATURE = re.compile(r"[0-9a-f]{64}")
PRESS_FIELDS = ("notification_id", "answer", "user", "interaction")
SIGNING_SECRET = "signing"
AddressState = Literal["pending", "live", "failing", "revoked"]
Failure = Literal["retryable", "permanent", "ambiguous"]


class VendorTimeout(Exception):
    """An ambiguous failure: the vendor call began and no answer came back."""


class FakeChannelViolation(AssertionError):
    """A call the port forbids its caller to make: the test that made it fails."""


@dataclasses.dataclass(frozen=True)
class Shown:
    """A message as the fake's recipient would see it."""

    text: str
    link: str
    buttons: tuple[AnswerOption, ...] = ()


@dataclasses.dataclass(frozen=True)
class Record:
    """One applied `send` or `edit`, with the message as it was then shown."""

    op: Literal["send", "edit"]
    ref: DeliveryRef
    address: Address
    notification_id: str
    shown: Shown
    update: Notification | NotificationUpdate | None = None


class FakeChannel:
    """The strict fake channel; see the module docstring."""

    capabilities: ClassVar[ChannelCapabilities] = ChannelCapabilities(
        buttons=True, inbound=True, edit=True
    )
    channel: ClassVar[str] = "fake"

    def __init__(self, settings: Mapping[str, str], secret: Callable[[str], bytes]) -> None:
        self.settings = dict(settings)
        self._key = secret(SIGNING_SECRET)
        self.states: dict[tuple[str, str], AddressState] = {}
        self.log: list[Record] = []
        self.sent: dict[DeliveryRef, tuple[Address, str]] = {}
        self._fail: dict[str, Failure] = {}
        self._refs = itertools.count(1)

    @classmethod
    def configured(
        cls, *, buttons: bool = True, inbound: bool = True, edit: bool = True
    ) -> type[FakeChannel]:
        """A fake class with other capabilities (static, as the loader reads them)."""
        capabilities = ChannelCapabilities(buttons=buttons, inbound=inbound, edit=edit)
        return type(f"{cls.__name__}Configured", (cls,), {"capabilities": capabilities})

    # What the test sets up.

    def mark(self, address: Address, state: AddressState) -> None:
        self.states[(address.channel, address.value)] = state

    def fail_next(self, op: Literal["send", "edit"], how: Failure) -> None:
        self._fail[op] = how

    def shown(self, ref: DeliveryRef) -> Shown:
        """The message `ref` names as it is now shown."""
        return next(record.shown for record in reversed(self.log) if record.ref == ref)

    # The port.

    def send(self, address: Address, notification: Notification) -> DeliveryRef:
        if address.channel != self.channel:
            raise FakeChannelViolation(f"send to a {address.channel!r} address on {self.channel}")
        item = notification.item
        content = [
            name
            for name in ("project", "item_id", "title", "state", "reason")
            if item is not None and getattr(item, name)
        ]
        if notification.question:
            content.append("question")
        if content:
            raise FakeChannelViolation(
                f"send carries item content ({', '.join(content)}); content arrives only by a "
                "fill edit (SY-DEC-042 (2).5)"
            )
        state = self.states.get((address.channel, address.value))
        allowed = ("pending", "live") if notification.kind == "bind" else ("live",)
        if state not in allowed:
            raise FakeChannelViolation(
                f"{notification.kind} notification sent to a {state or 'unknown'} address "
                f"{address.value!r}"
            )
        self._one_tap_allowed(notification)
        ref = DeliveryRef(self.channel, f"msg-{next(self._refs)}")
        answers = notification.answers
        if notification.kind == "item":
            answers = tuple(dataclasses.replace(option, mode="console") for option in answers)
        shown = Shown(CONTENT_FREE_TEXT, notification.link, answers)
        failure = self._fail.pop("send", None)
        self._failing(failure, "send")
        self.log.append(Record("send", ref, address, notification.id, shown))
        if failure == "ambiguous":
            raise VendorTimeout("send: no answer from the fake vendor")
        self.sent[ref] = (address, notification.id)
        return ref

    def edit(self, ref: DeliveryRef, update: NotificationUpdate | Notification) -> None:
        if not self.capabilities.edit:
            raise FakeChannelViolation(f"edit on {self.channel}, whose capabilities have no edit")
        if ref not in self.sent:
            raise FakeChannelViolation(f"edit of {ref!r}, which this channel's send never returned")
        address, notification_id = self.sent[ref]
        if update_id(update) != notification_id:
            raise FakeChannelViolation(
                f"edit of {ref!r} (notification {notification_id}) with notification "
                f"{update_id(update)}"
            )
        if isinstance(update, NotificationUpdate):
            shown = self.render_update(update)
            if shown.buttons:
                raise FakeChannelViolation("a NotificationUpdate rendering adds a button")
        else:
            if not self.capabilities.inbound:
                raise FakeChannelViolation(
                    f"a fill on {self.channel}, whose capabilities have no inbound: content is "
                    "filled only on a channel with inbound and edit (SY-DEC-042 (2).5)"
                )
            if update.kind != "item":
                raise FakeChannelViolation(f"a fill of a {update.kind} notification")
            self._one_tap_allowed(update)
            shown = self.render_fill(update)
        failure = self._fail.pop("edit", None)
        self._failing(failure, "edit")
        self.log.append(Record("edit", ref, address, notification_id, shown, update))
        if failure == "ambiguous":
            raise VendorTimeout("edit: no answer from the fake vendor")

    def receive(self, request: InboundRequest) -> Answer:
        if not self.capabilities.inbound:
            raise NotInteractive(f"{self.channel} has no inbound path")
        signature = _header(request.headers, SIGNATURE_HEADER)
        if signature is None:
            raise SignatureRefused("no signature")
        if not isinstance(signature, str) or not SIGNATURE.fullmatch(signature):
            raise SignatureRefused("malformed signature")
        if not isinstance(request.body, bytes):
            raise SignatureRefused("no body bytes to verify")
        if not hmac.compare_digest(signature.encode("ascii"), self.sign(request.body).encode()):
            raise SignatureRefused("bad signature")
        try:
            payload = json.loads(request.body)
        except ValueError:
            raise NotAnAnswer("not JSON") from None
        if not isinstance(payload, dict) or payload.get("type") != "press":
            raise NotAnAnswer("not a button press")
        bad = [
            name
            for name in PRESS_FIELDS
            if not isinstance(payload.get(name), str) or not payload[name]
        ]
        if bad:
            raise NotAnAnswer(f"a press without {', '.join(bad)}")
        return Answer(
            notification_id=payload["notification_id"],
            answer=payload["answer"],
            address=Address(self.channel, payload["user"], {}),
            interaction=payload["interaction"],
        )

    # Rendering (a test may replace either to stand in for a faulty adapter).

    def render_update(self, update: NotificationUpdate) -> Shown:
        return Shown(CLOSED_TEXT, update.link)

    def render_fill(self, fill: Notification) -> Shown:
        item = fill.item
        lines = [item.title, item.state, item.reason] if item is not None else []
        text = "\n".join(line for line in [*lines, fill.question] if line)
        return Shown(text or CONTENT_FREE_TEXT, fill.link, fill.answers)

    # The vendor side: presses, signed as the fake vendor signs them.

    def sign(self, body: bytes) -> str:
        return hmac.new(self._key, body, hashlib.sha256).hexdigest()

    def press(
        self,
        address: Address,
        notification_id: str,
        answer: str,
        *,
        interaction: str | None = None,
        signed: bool = True,
        received_at: dt.datetime | None = None,
    ) -> InboundRequest:
        """A request for one press by `address`: a new press, or a replay of `interaction`."""
        body = json.dumps(
            {
                "type": "press",
                "notification_id": notification_id,
                "answer": answer,
                "user": address.value,
                "interaction": interaction or uuid.uuid4().hex,
            },
            sort_keys=True,
        ).encode()
        return self.request(body, signed=signed, received_at=received_at)

    def request(
        self, body: bytes, *, signed: bool = True, received_at: dt.datetime | None = None
    ) -> InboundRequest:
        headers = {"Content-Type": "application/json"}
        if signed:
            headers[SIGNATURE_HEADER] = self.sign(body)
        return InboundRequest(headers, body, received_at or dt.datetime.now(dt.UTC))

    def _one_tap_allowed(self, notification: Notification) -> None:
        if not any(option.mode == "one_tap" for option in notification.answers):
            return
        if not self.capabilities.buttons:
            raise FakeChannelViolation("a one-tap button on a channel without buttons")
        if not self.capabilities.inbound:
            raise FakeChannelViolation("a one-tap button on a channel without inbound")

    def _failing(self, failure: Failure | None, op: str) -> None:
        if failure == "retryable":
            raise DeliveryFailed(f"{op}: the fake vendor is unavailable", retryable=True)
        if failure == "permanent":
            raise DeliveryFailed(f"{op}: the fake vendor refused", retryable=False)


class FakeChannel2(FakeChannel):
    """A second fake channel, to load two adapters together."""

    channel: ClassVar[str] = "fake2"


def update_id(update: NotificationUpdate | Notification) -> str:
    return update.notification_id if isinstance(update, NotificationUpdate) else update.id


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def install(monkeypatch: Any, adapters: Mapping[str, object]) -> None:
    """Register `adapters` (name -> class) as the entry points of the group for this test."""
    table = dict(adapters)
    real = metadata.entry_points

    def entry_points(**kwargs: Any) -> Any:
        if kwargs.get("group") == GROUP:
            return [
                _Point(name, f"tests.fake_notify_channel:{name}", GROUP, adapter)
                for name, adapter in table.items()
            ]
        return real(**kwargs)

    monkeypatch.setattr(metadata, "entry_points", entry_points)


class _Point:
    """An entry point whose `load` returns a given object."""

    def __init__(self, name: str, value: str, group: str, loaded: object) -> None:
        self.name, self.value, self.group, self._loaded = name, value, group, loaded

    def load(self) -> object:
        return self._loaded
