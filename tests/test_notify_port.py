"""Acceptance (SY-DEC-042 (1), Build entry 1 notify half, (6).3; `sy-notify-dispatcher-v2`).

The channel port's types, `load_channels` over the entry-point group `sortyard.notify_channels`
(several adapters, a draining list, refusals at start before any adapter is constructed), and
the strict fake channel adapter holding to its capabilities and the content rule.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from collections.abc import Callable, Mapping
from typing import Any, ClassVar

import pytest

from sortyard.notify import (
    CLOSED_TEXT,
    CONTENT_FREE_TEXT,
    GROUP,
    Address,
    Answer,
    AnswerOption,
    ChannelCapabilities,
    DeliveryFailed,
    DeliveryRef,
    NotAnAnswer,
    Notification,
    NotificationItem,
    NotificationUpdate,
    NotifyChannel,
    NotifyConfigError,
    NotInteractive,
    SignatureRefused,
    load_channels,
    same_address,
)
from tests.fake_notify_channel import (
    FakeChannel,
    FakeChannel2,
    FakeChannelViolation,
    Shown,
    install,
)

KEY = b"test-signing-key"
EXPIRES = dt.datetime(2026, 12, 17, tzinfo=dt.UTC)
ALICE = Address("fake", "alice", {"token": "t-1"})
BOB = Address("fake", "bob")
BUTTONS = (
    AnswerOption("approve", "Approve", "one_tap"),
    AnswerOption("withdraw", "Withdraw", "console"),
)


def secrets(name: str) -> Callable[[str], bytes]:
    return lambda secret: f"{name}:{secret}".encode() if secret != "signing" else KEY


def notification(
    id: str = "n-1", kind: str = "item", *, question: str = "", **item: str
) -> Notification:
    return Notification(
        id=id,
        kind=kind,  # type: ignore[arg-type]
        item=NotificationItem(workspace="acme", **item),
        question=question,
        answers=BUTTONS if kind == "item" else (AnswerOption("confirm", "Confirm", "one_tap"),),
        link=f"https://sortyard.example/notify/{id}",
        expires=EXPIRES,
    )


def fill(id: str = "n-1") -> Notification:
    return dataclasses.replace(
        notification(id),
        item=NotificationItem("acme", "web", "it-7", "Ship it", "escalated", "tests red"),
        question="Retry?",
    )


def fake(**capabilities: bool) -> FakeChannel:
    channel = FakeChannel.configured(**capabilities)({}, secrets("fake"))
    channel.mark(ALICE, "live")
    return channel


# CASE 1-5: the port types and load_channels.


def test_two_channels_load_together_each_with_its_own_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, {"fake": FakeChannel, "fake2": FakeChannel2})
    asked: list[str] = []

    def secret_for(name: str) -> Callable[[str], bytes]:
        asked.append(name)
        return secrets(name)

    environ = {
        "SORTYARD_NOTIFY_CHANNELS": " fake, fake2 ",
        "SORTYARD_NOTIFY_FAKE_REGION": "eu",
        "SORTYARD_NOTIFY_FAKE_SENDER": "bot",
        "SORTYARD_NOTIFY_FAKE2_REGION": "us",
        "SORTYARD_OTHER": "x",
    }
    channels = load_channels(environ, secret_for)
    assert set(channels.enabled) == {"fake", "fake2"}
    assert channels.draining == {}
    one, two = channels.enabled["fake"], channels.enabled["fake2"]
    assert type(one) is FakeChannel and type(two) is FakeChannel2
    assert isinstance(one, FakeChannel) and isinstance(two, FakeChannel)
    assert one.settings == {"REGION": "eu", "SENDER": "bot"}
    assert two.settings == {"REGION": "us"}
    assert asked == ["fake", "fake2"]
    assert isinstance(one, NotifyChannel)


def test_an_unknown_name_stops_loading_naming_it_and_the_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, {"fake": FakeChannel, "fake2": FakeChannel2})
    with pytest.raises(NotifyConfigError) as caught:
        load_channels({"SORTYARD_NOTIFY_CHANNELS": "fake,matrix"}, secrets)
    assert "'matrix'" in str(caught.value)
    assert "fake, fake2" in str(caught.value)
    assert GROUP in str(caught.value)
    with pytest.raises(NotifyConfigError, match=r"'teams'.*known: fake, fake2"):
        load_channels({"SORTYARD_NOTIFY_DRAINING_CHANNELS": "teams"}, secrets)


def test_a_name_in_both_lists_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[str] = []

    class Counted(FakeChannel):
        def __init__(self, settings: Mapping[str, str], secret: Callable[[str], bytes]) -> None:
            built.append("x")
            super().__init__(settings, secret)

    install(monkeypatch, {"fake": Counted, "fake2": FakeChannel2})
    with pytest.raises(NotifyConfigError, match="fake2 named in both"):
        load_channels(
            {
                "SORTYARD_NOTIFY_CHANNELS": "fake,fake2",
                "SORTYARD_NOTIFY_DRAINING_CHANNELS": "fake2",
            },
            secrets,
        )
    assert built == []


def test_a_draining_only_channel_is_loaded_as_draining(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, {"fake": FakeChannel, "fake2": FakeChannel2})
    channels = load_channels(
        {
            "SORTYARD_NOTIFY_CHANNELS": "fake",
            "SORTYARD_NOTIFY_DRAINING_CHANNELS": "fake2",
            "SORTYARD_NOTIFY_FAKE2_MODE": "drain",
        },
        secrets,
    )
    assert set(channels.enabled) == {"fake"}
    assert set(channels.draining) == {"fake2"}
    assert channels.draining["fake2"].settings == {"MODE": "drain"}  # type: ignore[attr-defined]


class _Raises:
    def __init__(self, settings: Mapping[str, str], secret: Callable[[str], bytes]) -> None:
        raise AssertionError("constructed before it was checked")

    def send(self, address: Address, notification: Notification) -> DeliveryRef:
        raise NotImplementedError

    def receive(self, request: Any) -> Answer:
        raise NotImplementedError


class NoEdit(_Raises):
    capabilities: ClassVar[ChannelCapabilities] = ChannelCapabilities(True, True, True)


class NoCapabilities(_Raises):
    def edit(self, ref: DeliveryRef, update: Any) -> None:
        raise NotImplementedError


class DictCapabilities(NoCapabilities):
    capabilities: ClassVar[Any] = {"buttons": True, "inbound": True, "edit": True}


class InstanceCapabilities(NoCapabilities):
    """`capabilities` only on an instance: the loader reads the class, so it has none."""

    def __init__(self, settings: Mapping[str, str], secret: Callable[[str], bytes]) -> None:
        self.capabilities = ChannelCapabilities(True, True, True)
        super().__init__(settings, secret)


@pytest.mark.parametrize(
    ("adapter", "reason"),
    [
        (NoEdit, "has no edit"),
        (NoCapabilities, "no static ChannelCapabilities"),
        (DictCapabilities, "no static ChannelCapabilities.*dict"),
        (InstanceCapabilities, "no static ChannelCapabilities"),
    ],
)
def test_a_class_off_the_port_is_refused_before_it_is_made(
    monkeypatch: pytest.MonkeyPatch, adapter: type, reason: str
) -> None:
    install(monkeypatch, {"fake": FakeChannel, "odd": adapter})
    with pytest.raises(NotifyConfigError, match=f"'odd'.*{reason}"):
        load_channels({"SORTYARD_NOTIFY_CHANNELS": "fake,odd"}, secrets)


def test_answer_needs_an_interaction_and_addresses_compare_on_channel_and_value() -> None:
    with pytest.raises(ValueError, match="interaction"):
        Answer("n-1", "approve", ALICE, "")
    assert Answer("n-1", "approve", ALICE, "press-1").interaction == "press-1"
    assert same_address(ALICE, Address("fake", "alice", {}))
    assert not same_address(ALICE, Address("fake2", "alice", {"token": "t-1"}))
    assert not same_address(ALICE, BOB)
    assert CONTENT_FREE_TEXT == "A Sortyard item needs your answer"
    assert CLOSED_TEXT == "This question is closed; open Sortyard to see what was decided"
    failed = DeliveryFailed("gone", retryable=False)
    assert (failed.reason, failed.retryable) == ("gone", False)
    with pytest.raises(dataclasses.FrozenInstanceError):
        ALICE.value = "mallory"  # type: ignore[misc]


# CASE 6-8: the strict fake channel.


def test_the_fake_holds_to_its_capabilities() -> None:
    quiet = fake(inbound=False)
    with pytest.raises(NotInteractive):
        quiet.receive(quiet.press(ALICE, "n-1", "approve"))

    no_edit = fake(edit=False)
    ref = no_edit.send(ALICE, notification())
    with pytest.raises(FakeChannelViolation, match="no edit"):
        no_edit.edit(ref, NotificationUpdate("n-1", "https://sortyard.example/x"))

    channel = fake()
    ref = channel.send(ALICE, notification())
    with pytest.raises(FakeChannelViolation, match="never returned"):
        channel.edit(DeliveryRef("fake", "msg-99"), NotificationUpdate("n-1", "l"))
    channel.render_update = lambda update: Shown(CLOSED_TEXT, update.link, BUTTONS[:1])  # type: ignore[method-assign]
    with pytest.raises(FakeChannelViolation, match="adds a button"):
        channel.edit(ref, NotificationUpdate("n-1", "l"))
    assert [record.op for record in channel.log] == ["send"]


@pytest.mark.parametrize(
    "content",
    [{"title": "Ship it"}, {"reason": "tests red"}, {"question": "Retry?"}],
)
def test_the_fake_fails_a_send_carrying_item_content(content: dict[str, str]) -> None:
    channel = fake()
    with pytest.raises(FakeChannelViolation, match="item content"):
        channel.send(ALICE, notification(**content))
    assert channel.log == []


@pytest.mark.parametrize("state", ["pending", "failing", "revoked", None])
def test_the_fake_fails_an_item_notification_to_an_address_not_live(state: str | None) -> None:
    channel = fake()
    if state is not None:
        channel.mark(BOB, state)  # type: ignore[arg-type]
    with pytest.raises(FakeChannelViolation, match=f"{state or 'unknown'} address"):
        channel.send(BOB, notification())
    assert channel.log == []


def test_the_fake_sends_a_bind_notification_to_a_pending_address() -> None:
    channel = fake()
    channel.mark(BOB, "pending")
    ref = channel.send(BOB, notification("b-1", kind="bind"))
    assert channel.shown(ref).text == CONTENT_FREE_TEXT


def test_the_fake_builds_answers_only_from_signed_presses() -> None:
    channel = fake()
    channel.send(ALICE, notification())
    press = channel.press(ALICE, "n-1", "approve")
    answer = channel.receive(press)
    assert (answer.notification_id, answer.answer) == ("n-1", "approve")
    assert same_address(answer.address, ALICE) and answer.address.material == {}
    # A vendor retry of the same press, and a new press.
    assert channel.receive(channel.press(ALICE, "n-1", "approve", interaction=answer.interaction))
    replayed = channel.receive(press)
    assert replayed.interaction == answer.interaction
    assert channel.receive(channel.press(ALICE, "n-1", "approve")).interaction != (
        answer.interaction
    )
    # Unsigned, or signed with another key, or a body altered after signing.
    with pytest.raises(SignatureRefused):
        channel.receive(channel.press(ALICE, "n-1", "approve", signed=False))
    other = FakeChannel({}, lambda name: b"another key")
    with pytest.raises(SignatureRefused):
        channel.receive(other.press(ALICE, "n-1", "approve"))
    tampered = dataclasses.replace(press, body=press.body.replace(b"alice", b"mallo"))
    with pytest.raises(SignatureRefused):
        channel.receive(tampered)
    # Signed, but not a press.
    with pytest.raises(NotAnAnswer):
        channel.receive(channel.request(json.dumps({"type": "message", "text": "hi"}).encode()))


def test_the_fake_records_sends_and_edits_in_order_as_shown() -> None:
    channel = fake()
    ref = channel.send(ALICE, notification())
    channel.edit(ref, fill())
    channel.edit(ref, NotificationUpdate("n-1", "https://sortyard.example/notify/n-1"))
    assert [record.op for record in channel.log] == ["send", "edit", "edit"]
    sent, filled, closed = (record.shown for record in channel.log)
    assert sent == Shown(CONTENT_FREE_TEXT, "https://sortyard.example/notify/n-1", BUTTONS)
    assert "Ship it" in filled.text and "Retry?" in filled.text and filled.buttons == BUTTONS
    assert closed == Shown(CLOSED_TEXT, "https://sortyard.example/notify/n-1", ())
    assert channel.shown(ref) == closed
    assert all(record.ref == ref and record.address == ALICE for record in channel.log)


@pytest.mark.parametrize("op", ["send", "edit"])
def test_the_fake_fails_the_next_call_as_told(op: str) -> None:
    channel = fake()
    ref = channel.send(ALICE, notification())

    def call() -> None:
        if op == "send":
            channel.send(ALICE, notification("n-2"))
        else:
            channel.edit(ref, NotificationUpdate("n-1", "l"))

    channel.fail_next(op, "retryable")  # type: ignore[arg-type]
    with pytest.raises(DeliveryFailed) as caught:
        call()
    assert caught.value.retryable and len(channel.log) == 1
    channel.fail_next(op, "permanent")  # type: ignore[arg-type]
    with pytest.raises(DeliveryFailed) as caught:
        call()
    assert not caught.value.retryable and len(channel.log) == 1
    channel.fail_next(op, "ambiguous")  # type: ignore[arg-type]
    with pytest.raises(DeliveryFailed) as caught:
        call()
    assert caught.value.retryable
    assert len(channel.log) == 2 and channel.log[-1].op == op
    call()  # only the next call fails
    assert len(channel.log) == 3
