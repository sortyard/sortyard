"""The notification channel port (SY-DEC-042 (1)).

Every type a core caller sees of a channel adapter. An adapter is a class with a static
`capabilities` attribute and `send`, `receive` and `edit`, constructed as
`factory(settings, secret)`: `settings` are its `SORTYARD_NOTIFY_<NAME>_*` variables with the
prefix removed, `secret(name)` reads one of its named secrets. `receive` is called only on an
adapter with `capabilities.inbound`, `edit` only on one with `capabilities.edit` and with a ref
that adapter returned from `send`.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import ClassVar, Literal, Protocol, runtime_checkable

# The only text a `send` shows (SY-DEC-042 (2).5): content arrives later by a `fill` edit.
CONTENT_FREE_TEXT = "A Sortyard item needs your answer"
# The text an applied `NotificationUpdate` shows (SY-DEC-042 (1).1), with its link only.
CLOSED_TEXT = "This question is closed; open Sortyard to see what was decided"


@dataclass(frozen=True)
class Address:
    """Where an adapter sends, and who it reads back from a verified request. `value` is the
    identity of the address; `material` is per-address delivery material that is not identity
    (empty for a channel that needs none, and in an `Address` that `receive` builds)."""

    channel: str
    value: str
    material: Mapping[str, str] = field(default_factory=dict)


def same_address(a: Address, b: Address) -> bool:
    """Whether two addresses are the same: on `(channel, value)`, ignoring `material`."""
    return (a.channel, a.value) == (b.channel, b.value)


@dataclass(frozen=True)
class NotificationItem:
    """The item a notification is about. In a `Notification` given to `send` only `workspace`
    is filled; the rest arrives only in a `fill` given to `edit` ((2).5)."""

    workspace: str
    project: str = ""
    item_id: str = ""
    title: str = ""
    state: str = ""
    reason: str = ""


@dataclass(frozen=True)
class AnswerOption:
    """One button: `one_tap` answers from the channel, `console` opens the console's link."""

    answer: str
    label: str
    mode: Literal["one_tap", "console"]


@dataclass(frozen=True)
class Notification:
    """A message to one address. `id` is unique per (notification, address)."""

    id: str
    kind: Literal["bind", "item"]
    item: NotificationItem | None
    question: str
    answers: tuple[AnswerOption, ...]
    link: str
    expires: dt.datetime


@dataclass(frozen=True)
class DeliveryRef:
    """The vendor's id for what `send` delivered, so the message can be edited."""

    channel: str
    ref: str


@dataclass(frozen=True)
class NotificationUpdate:
    """That a notification's message is closed: the adapter shows `CLOSED_TEXT` with `link`,
    removes the buttons and never adds one. It carries no outcome."""

    notification_id: str
    link: str


@dataclass(frozen=True)
class Answer:
    """A verified press: `address` is who the vendor says acted, `interaction` the vendor's
    identifier of the press (the same for a retry of one press, new for a new press)."""

    notification_id: str
    answer: str
    address: Address
    interaction: str

    def __post_init__(self) -> None:
        if not self.interaction:
            raise ValueError("an Answer needs the interaction that names the press")


@dataclass(frozen=True)
class InboundRequest:
    """The raw HTTP request, so an adapter can verify a signature over the exact bytes."""

    headers: Mapping[str, str]
    body: bytes
    received_at: dt.datetime


@dataclass(frozen=True)
class ChannelCapabilities:
    buttons: bool
    inbound: bool
    edit: bool


class DeliveryFailed(Exception):
    """`send` or `edit` did not deliver; `retryable` says whether trying again may."""

    def __init__(self, reason: str, retryable: bool) -> None:
        self.reason = reason
        self.retryable = retryable
        super().__init__(f"{reason} ({'retryable' if retryable else 'permanent'})")


class SignatureRefused(Exception):
    """An inbound request whose vendor signature did not verify."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class NotAnAnswer(Exception):
    """A verified inbound request that is not a button press."""


class NotInteractive(Exception):
    """`receive` on an adapter without `inbound`."""


SecretReader = Callable[[str], bytes]


@runtime_checkable
class NotifyChannel(Protocol):
    """A notification channel adapter (SY-DEC-042 (1))."""

    capabilities: ClassVar[ChannelCapabilities]

    def send(self, address: Address, notification: Notification) -> DeliveryRef: ...

    def receive(self, request: InboundRequest) -> Answer: ...

    def edit(self, ref: DeliveryRef, update: NotificationUpdate | Notification) -> None: ...
