"""Acceptance (SY-DEC-042 Build entry 7): the Telegram channel adapter, CASE 1-8.

The adapter is loaded by name through `sortyard.notify.loader` (its entry point `telegram`) and
driven against the strict fake Telegram (tests/fake_telegram.py), which holds every call to the
vendored contract (tests/contracts/telegram).
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable, Iterator

import pytest

from sortyard.notify.loader import load_channels
from sortyard.notify.ports import (
    CLOSED_TEXT,
    CONTENT_FREE_TEXT,
    Address,
    AnswerOption,
    DeliveryFailed,
    DeliveryRef,
    NotAnAnswer,
    Notification,
    NotificationItem,
    NotificationUpdate,
    NotifyChannel,
    SignatureRefused,
)
from tests.fake_telegram import FakeTelegram

TOKEN = "123456:AAH-secret-bot-token_x"
WEBHOOK_SECRET = "hook-secret_1"
USER = 424242
LINK = "https://sortyard.example/console/n/1"


@pytest.fixture
def fake() -> Iterator[FakeTelegram]:
    server = FakeTelegram(TOKEN, WEBHOOK_SECRET)
    yield server
    server.close()
    assert server.violations == []


@pytest.fixture
def channel(fake: FakeTelegram) -> NotifyChannel:
    def secret_for(name: str) -> Callable[[str], bytes]:
        assert name == "telegram"
        return {"bot_token": TOKEN.encode(), "webhook_secret": WEBHOOK_SECRET.encode()}.__getitem__

    environ = {
        "SORTYARD_NOTIFY_CHANNELS": "telegram",
        "SORTYARD_NOTIFY_TELEGRAM_API_BASE": fake.api_base,
    }
    return load_channels(environ, secret_for).enabled["telegram"]


def notification(answers: tuple[AnswerOption, ...] | None = None) -> Notification:
    return Notification(
        id=uuid.uuid4().hex,
        kind="item",
        item=NotificationItem(
            workspace="acme",
            project="shop",
            item_id="it-7",
            title="Secret title",
            state="held",
            reason="Secret reason",
        ),
        question="Secret question?",
        answers=answers
        or (
            AnswerOption("approve", "Approve", "one_tap"),
            AnswerOption("reject", "Reject", "one_tap"),
            AnswerOption("details", "Details", "console"),
        ),
        link=LINK,
        expires=dt.datetime(2027, 1, 1, tzinfo=dt.UTC),
    )


def test_case1_send_shows_only_the_content_free_message(
    fake: FakeTelegram, channel: NotifyChannel
) -> None:
    assert channel.capabilities.buttons and channel.capabilities.inbound
    assert channel.capabilities.edit
    n = notification()
    ref = channel.send(Address("telegram", str(USER)), n)
    assert [m for m, _ in fake.calls] == ["sendMessage"]
    assert fake.calls[0][1]["chat_id"] == USER
    (message,) = fake.chat(USER)
    assert CONTENT_FREE_TEXT in message.text and "acme" in message.text
    for secret in ("Secret title", "Secret reason", "Secret question?"):
        assert secret not in message.text
        assert all(secret not in b["text"] for b in message.buttons)
    assert message.buttons and all(set(b) == {"text", "url"} for b in message.buttons)
    assert all(b["url"] == LINK for b in message.buttons)
    assert ref == DeliveryRef("telegram", f"{USER}/{message.message_id}")


def test_case2_fill_shows_content_and_one_callback_button_per_one_tap_answer(
    fake: FakeTelegram, channel: NotifyChannel
) -> None:
    n = notification()
    ref = channel.send(Address("telegram", str(USER)), n)
    channel.edit(ref, n)
    assert [m for m, _ in fake.calls] == ["sendMessage", "editMessageText"]
    (message,) = fake.chat(USER)
    assert message.edited
    for content in ("Secret title", "Secret reason", "Secret question?", "acme"):
        assert content in message.text
    callbacks = [b for b in message.buttons if "callback_data" in b]
    assert [b["text"] for b in callbacks] == ["Approve", "Reject"]
    assert all(len(b["callback_data"].encode()) <= 64 for b in callbacks)
    assert all(n.id in b["callback_data"] for b in callbacks)
    assert any(b.get("url") == LINK and b["text"] == "Details" for b in message.buttons)


def test_case3_closing_edit_removes_the_keyboard_in_one_call(
    fake: FakeTelegram, channel: NotifyChannel
) -> None:
    n = notification()
    ref = channel.send(Address("telegram", str(USER)), n)
    channel.edit(ref, n)
    channel.edit(ref, NotificationUpdate(n.id, LINK))
    method, params = fake.calls[-1]
    assert method == "editMessageText" and "reply_markup" not in params
    assert "editMessageReplyMarkup" not in [m for m, _ in fake.calls]
    (message,) = fake.chat(USER)
    assert CLOSED_TEXT in message.text and LINK in message.text
    assert message.buttons == []
    assert "Secret title" not in message.text


def test_case4_a_notification_never_filled_stays_content_free(
    fake: FakeTelegram, channel: NotifyChannel
) -> None:
    channel.send(Address("telegram", str(USER)), notification())
    (message,) = fake.chat(USER)
    assert not message.edited
    assert message.text.startswith(CONTENT_FREE_TEXT)
    assert "Secret" not in message.text
    assert all("callback_data" not in b for b in message.buttons)


def filled(fake: FakeTelegram, channel: NotifyChannel) -> tuple[Notification, object]:
    n = notification()
    ref = channel.send(Address("telegram", str(USER)), n)
    channel.edit(ref, n)
    (message,) = fake.chat(USER)
    return n, message


def test_case5_a_press_gives_an_answer_from_the_presser(
    fake: FakeTelegram, channel: NotifyChannel
) -> None:
    n, message = filled(fake, channel)
    approve = message.buttons[0]["callback_data"]  # type: ignore[attr-defined]
    update = fake.callback_update(message, approve, USER)  # type: ignore[arg-type]
    answer = channel.receive(fake.deliver(update))
    assert answer.notification_id == n.id and answer.answer == "approve"
    assert answer.address == Address("telegram", str(USER))
    assert answer.interaction == update["callback_query"]["id"]
    again = channel.receive(fake.deliver(update))
    assert again.interaction == answer.interaction
    second = channel.receive(
        fake.deliver(fake.callback_update(message, approve, USER))  # type: ignore[arg-type]
    )
    assert second.interaction != answer.interaction


def test_case6_a_missing_or_wrong_secret_header_is_refused(
    fake: FakeTelegram, channel: NotifyChannel
) -> None:
    _, message = filled(fake, channel)
    data = message.buttons[0]["callback_data"]  # type: ignore[attr-defined]
    update = fake.callback_update(message, data, USER)  # type: ignore[arg-type]
    with pytest.raises(SignatureRefused):
        channel.receive(fake.deliver(update, secret=None))
    with pytest.raises(SignatureRefused):
        channel.receive(fake.deliver(update, secret="hook-secret_2"))
    with pytest.raises(SignatureRefused):
        channel.receive(fake.deliver(update, secret=""))


def test_case7_start_binds_and_other_updates_are_not_answers(
    fake: FakeTelegram, channel: NotifyChannel
) -> None:
    nid = uuid.uuid4().hex
    update = fake.text_update(f"/start {nid}", USER)
    answer = channel.receive(fake.deliver(update))
    assert (answer.notification_id, answer.answer) == (nid, "confirm")
    assert answer.address == Address("telegram", str(USER))
    assert answer.interaction == str(update["update_id"])
    _, message = filled(fake, channel)
    data = message.buttons[0]["callback_data"]  # type: ignore[attr-defined]
    group = fake.callback_update(message, data, USER, chat_type="group")  # type: ignore[arg-type]
    with pytest.raises(NotAnAnswer):
        channel.receive(fake.deliver(group))
    with pytest.raises(NotAnAnswer):
        channel.receive(fake.deliver(fake.text_update("hello", USER)))
    with pytest.raises(NotAnAnswer):
        channel.receive(fake.deliver(fake.text_update(f"/start {nid}", USER, "group")))


def test_case8_errors_are_classified_and_never_carry_the_token(
    fake: FakeTelegram, channel: NotifyChannel
) -> None:
    long = notification((AnswerOption("a" * 40, "Long", "one_tap"),))
    ref = channel.send(Address("telegram", str(USER)), long)
    before = len(fake.calls)
    with pytest.raises(DeliveryFailed) as refused:
        channel.edit(ref, long)
    assert not refused.value.retryable and len(fake.calls) == before
    reasons = [refused.value.reason]

    n = notification()
    with pytest.raises(DeliveryFailed) as gone:
        channel.edit(DeliveryRef("telegram", f"{USER}/999999"), n)
    assert not gone.value.retryable and "message to edit not found" in gone.value.reason
    reasons.append(gone.value.reason)

    fake.fail_next(429, f"Too Many Requests: retry after 3 (bot{TOKEN})")
    with pytest.raises(DeliveryFailed) as busy:
        channel.edit(ref, n)
    assert busy.value.retryable
    reasons.append(busy.value.reason)

    fake.fail_next(403, "Forbidden: bot was blocked by the user")
    with pytest.raises(DeliveryFailed) as blocked:
        channel.send(Address("telegram", str(USER)), n)
    assert not blocked.value.retryable
    reasons.append(blocked.value.reason)

    fake.fail_next(502, "Bad Gateway")
    with pytest.raises(DeliveryFailed) as down:
        channel.send(Address("telegram", str(USER)), n)
    assert down.value.retryable
    reasons.append(down.value.reason)

    assert all(TOKEN not in reason for reason in reasons)
