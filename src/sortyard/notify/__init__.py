"""The notification service's core (SY-DEC-042): the channel port and its loader.

Channel adapters are Python entry points of the group `sortyard.notify_channels`
(`sortyard.notify.loader`); the port they implement is `sortyard.notify.ports.NotifyChannel`.
Nothing here imports a vendor SDK (only `sortyard.notify.adapters` may) or the engine, kernel,
lane or API packages (tests/test_notify_boundary.py).
"""

from sortyard.notify.loader import GROUP, Channels, NotifyConfigError, load_channels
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
    NotificationItem,
    NotificationUpdate,
    NotifyChannel,
    NotInteractive,
    SignatureRefused,
    same_address,
)

__all__ = [
    "CLOSED_TEXT",
    "CONTENT_FREE_TEXT",
    "GROUP",
    "Address",
    "Answer",
    "AnswerOption",
    "ChannelCapabilities",
    "Channels",
    "DeliveryFailed",
    "DeliveryRef",
    "InboundRequest",
    "NotAnAnswer",
    "NotInteractive",
    "Notification",
    "NotificationItem",
    "NotificationUpdate",
    "NotifyChannel",
    "NotifyConfigError",
    "SignatureRefused",
    "load_channels",
    "same_address",
]
