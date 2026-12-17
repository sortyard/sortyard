"""Acceptance (SY-DEC-042 Build entry 6): the Slack channel adapter against the strict fake.

CASE 1-8 of sy-notify-slack-v2, through `sortyard.notify.adapters.slack` loaded by its entry
point name, talking HTTP to tests/fake_slack.py.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import importlib.metadata
import json
import re
import urllib.parse
from collections.abc import Iterator

import pytest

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
from tests.fake_slack import BOT_TOKEN, SIGNING_SECRET, TEAM_ID, FakeSlack

USER = "U0ALICE001"
ADDRESS = Address("slack", f"{TEAM_ID}/{USER}")
LINK = "https://sortyard.example/console/items/it-7"
SECRETS = {"bot_token": BOT_TOKEN.encode(), "signing_secret": SIGNING_SECRET}


def _factory() -> object:
    (entry,) = [
        e
        for e in importlib.metadata.entry_points(group="sortyard.notify_channels")
        if e.name == "slack"
    ]
    return entry.load()


@pytest.fixture
def slack() -> Iterator[FakeSlack]:
    fake = FakeSlack(workspace_users={USER})
    fake.base = fake.start()  # type: ignore[attr-defined]
    try:
        yield fake
    finally:
        fake.stop()


@pytest.fixture
def adapter(slack: FakeSlack) -> NotifyChannel:
    factory = _factory()
    channel = factory({"API_BASE": slack.base}, SECRETS.__getitem__)  # type: ignore[operator,attr-defined]
    assert isinstance(channel, NotifyChannel)
    return channel


ANSWERS = (
    AnswerOption("approve", "Approve", "one_tap"),
    AnswerOption("reject", "Reject", "one_tap"),
    AnswerOption("discuss", "Discuss in console", "console"),
)
FULL = NotificationItem(
    workspace="acme-ws",
    project="rocket",
    item_id="it-7",
    title="Secret launch plan title",
    state="held",
    reason="Reason text that is private",
)
QUESTION = "Ship the private change?"


def note(item: NotificationItem | None, question: str = "") -> Notification:
    return Notification(
        id="n-42",
        kind="item",
        item=item,
        question=question,
        answers=ANSWERS,
        link=LINK,
        expires=dt.datetime(2027, 1, 1, tzinfo=dt.UTC),
    )


SENT = note(NotificationItem(workspace="acme-ws"))
FILLED = note(FULL, QUESTION)


def where(ref: DeliveryRef) -> tuple[str, str]:
    channel, _, ts = ref.ref.partition("/")
    return channel, ts


def test_case1_send_posts_content_free_to_dm(slack: FakeSlack, adapter: NotifyChannel) -> None:
    ref = adapter.send(ADDRESS, SENT)
    assert [c.method for c in slack.calls] == ["conversations.open", "chat.postMessage"]
    assert slack.calls[0].params["users"] == USER
    channel = slack.calls[0].response["channel"]["id"]
    assert slack.calls[1].params["channel"] == channel
    assert ref == DeliveryRef("slack", f"{channel}/{slack.calls[1].response['ts']}")
    shown = slack.shown_text(*where(ref))
    assert CONTENT_FREE_TEXT in shown and "acme-ws" in shown
    for secret in (FULL.title, FULL.reason, QUESTION):
        assert secret not in json.dumps(slack.calls[1].params)
    buttons = slack.buttons(*where(ref))
    assert [b["text"]["text"] for b in buttons] == [a.label for a in ANSWERS]
    assert all(b["url"] == LINK and "value" not in b for b in buttons)


def test_case2_fill_shows_content_and_one_tap_buttons(
    slack: FakeSlack, adapter: NotifyChannel
) -> None:
    ref = adapter.send(ADDRESS, SENT)
    adapter.edit(ref, FILLED)
    assert slack.calls[-1].method == "chat.update" and slack.calls[-1].status == 200
    assert (slack.calls[-1].params["channel"], slack.calls[-1].params["ts"]) == where(ref)
    shown = slack.shown_text(*where(ref))
    for content in (FULL.title, FULL.reason, QUESTION):
        assert content in shown
    actions = [b for b in slack.buttons(*where(ref)) if "value" in b]
    assert len(actions) == 2
    for button, option in zip(actions, ANSWERS[:2], strict=True):
        assert json.loads(button["value"]) == {"n": "n-42", "a": option.answer}
    links = [b for b in slack.buttons(*where(ref)) if "url" in b]
    assert [b["text"]["text"] for b in links] == ["Discuss in console"]


def test_case3_update_closes(slack: FakeSlack, adapter: NotifyChannel) -> None:
    ref = adapter.send(ADDRESS, SENT)
    adapter.edit(ref, FILLED)
    adapter.edit(ref, NotificationUpdate("n-42", LINK))
    assert slack.calls[-1].method == "chat.update"
    shown = slack.shown_text(*where(ref))
    assert CLOSED_TEXT in shown and LINK in shown
    assert FULL.title not in shown
    assert slack.buttons(*where(ref)) == []


def test_case4_never_filled_stays_content_free(slack: FakeSlack, adapter: NotifyChannel) -> None:
    ref = adapter.send(ADDRESS, SENT)
    shown = slack.shown_text(*where(ref))
    assert CONTENT_FREE_TEXT in shown
    assert all("value" not in b for b in slack.buttons(*where(ref)))
    # A fill with an empty item gives the same content-free rendering.
    before = slack.shown(*where(ref))
    adapter.edit(ref, note(NotificationItem(workspace="acme-ws")))
    assert slack.shown(*where(ref)) == before


def _filled(slack: FakeSlack, adapter: NotifyChannel) -> tuple[str, str]:
    ref = adapter.send(ADDRESS, SENT)
    adapter.edit(ref, FILLED)
    return where(ref)


def test_case5_receive_press(slack: FakeSlack, adapter: NotifyChannel) -> None:
    channel, ts = _filled(slack, adapter)
    request = slack.press(channel, ts, "sortyard_answer_1", USER)
    answer = adapter.receive(request)
    payload = json.loads(urllib.parse.parse_qs(request.body.decode())["payload"][0])
    assert answer.notification_id == "n-42" and answer.answer == "reject"
    assert answer.address == Address("slack", f"{TEAM_ID}/{USER}")
    assert answer.interaction == payload["trigger_id"]
    # A button value naming another user changes nothing: the address is the payload's.
    forged = json.dumps({"n": "n-42", "a": "approve", "u": "U0MALLORY1", "t": "T0OTHER"})
    answer = adapter.receive(slack.press(channel, ts, "sortyard_answer_0", USER, value=forged))
    assert answer.address == ADDRESS and answer.answer == "approve"


def test_case6_replay_is_same_interaction(slack: FakeSlack, adapter: NotifyChannel) -> None:
    channel, ts = _filled(slack, adapter)
    request = slack.press(channel, ts, "sortyard_answer_0", USER)
    first = adapter.receive(request)
    assert adapter.receive(request).interaction == first.interaction
    second = adapter.receive(slack.press(channel, ts, "sortyard_answer_0", USER))
    assert second.interaction != first.interaction


def test_case7_refusals(slack: FakeSlack, adapter: NotifyChannel) -> None:
    channel, ts = _filled(slack, adapter)
    old = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=6)
    with pytest.raises(SignatureRefused):
        adapter.receive(slack.press(channel, ts, "sortyard_answer_0", USER, at=old))
    with pytest.raises(SignatureRefused):
        adapter.receive(
            slack.press(channel, ts, "sortyard_answer_0", USER, signing_secret=b"wrong")
        )
    request = slack.press(channel, ts, "sortyard_answer_0", USER)
    headers = {k: v for k, v in request.headers.items() if k != "X-Slack-Signature"}
    with pytest.raises(SignatureRefused):
        adapter.receive(dataclasses.replace(request, headers=headers))
    with pytest.raises(NotAnAnswer):
        adapter.receive(slack.press(channel, ts, "sortyard_answer_0", USER, kind="view_submission"))
    # A press of a URL button is not an answer either.
    with pytest.raises(NotAnAnswer):
        adapter.receive(slack.press(channel, ts, "sortyard_link_2", USER))


def test_case8_errors(slack: FakeSlack, adapter: NotifyChannel) -> None:
    ref = adapter.send(ADDRESS, SENT)
    slack.fail_next("chat.update", error="message_not_found")
    with pytest.raises(DeliveryFailed) as gone:
        adapter.edit(ref, FILLED)
    assert gone.value.retryable is False
    slack.fail_next("chat.update", status=429)
    with pytest.raises(DeliveryFailed) as limited:
        adapter.edit(ref, FILLED)
    assert limited.value.retryable is True
    for failure in (gone.value, limited.value):
        assert BOT_TOKEN not in failure.reason and BOT_TOKEN not in str(failure)


# -- the review round's findings, held through the adapter -------------------------------------


@pytest.mark.parametrize("blank", [b"", b"   ", b"\n"])
def test_empty_secrets_are_refused_at_construction(blank: bytes) -> None:
    from sortyard.notify.loader import NotifyConfigError

    factory = _factory()
    for name in ("signing_secret", "bot_token"):
        secrets = {**SECRETS, name: blank}
        with pytest.raises(NotifyConfigError):
            factory({}, secrets.__getitem__)  # type: ignore[operator]


class _Raw:
    """A one-route HTTP server answering every POST with `reply(handler)`; records headers."""

    def __init__(self, reply: object) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        seen = self.seen = []  # type: ignore[var-annotated]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                seen.append(dict(self.headers.items()))
                reply(self)  # type: ignore[operator]

            do_GET = do_POST

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/api"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _against(base: str) -> NotifyChannel:
    return _factory()({"API_BASE": base}, SECRETS.__getitem__)  # type: ignore[operator,no-any-return]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirects_are_not_followed_with_the_token(status: int) -> None:
    elsewhere = _Raw(lambda h: (h.send_response(200), h.end_headers()))

    def redirect(handler: object) -> None:
        handler.send_response(status)  # type: ignore[attr-defined]
        handler.send_header("Location", elsewhere.base + "/conversations.open")  # type: ignore[attr-defined]
        handler.send_header("Content-Length", "0")  # type: ignore[attr-defined]
        handler.end_headers()  # type: ignore[attr-defined]

    origin = _Raw(redirect)
    try:
        with pytest.raises(DeliveryFailed) as failed:
            _against(origin.base).send(ADDRESS, SENT)
        assert failed.value.retryable is False
        assert elsewhere.seen == []
    finally:
        origin.stop()
        elsewhere.stop()


def test_a_truncated_response_is_a_retryable_failure() -> None:
    def truncated(handler: object) -> None:
        handler.send_response(200)  # type: ignore[attr-defined]
        handler.send_header("Content-Length", "100")  # type: ignore[attr-defined]
        handler.end_headers()  # type: ignore[attr-defined]
        handler.wfile.write(b'{"ok": tr')  # type: ignore[attr-defined]
        handler.close_connection = True  # type: ignore[attr-defined]

    server = _Raw(truncated)
    try:
        with pytest.raises(DeliveryFailed) as failed:
            _against(server.base).send(ADDRESS, SENT)
        assert failed.value.retryable is True
    finally:
        server.stop()


MARKUP = (
    "<https://evil.example|Open Sortyard> <@U0BOSS001> <!channel> *bold* & more"
    "\n> quoted _italic_ ~strike~ `code` ```block``` :warning: <#C0GENERAL> <!here>"
)
FENCE = "\u200b"


def _unfenced_markers(text: str) -> str:
    """The mrkdwn markers of `text` that are not fenced by zero-width spaces
    (a `:` counts when a shortcode name could follow it)."""
    for marker in ("*", "_", "~", "`", ":", "&gt;"):
        text = text.replace(f"{FENCE}{marker}{FENCE}", "")
    text = re.sub(r":(?=$|[/\s])", "", text)  # a `:` no shortcode name follows
    return "".join(c for c in text.replace("&gt;", ">") if c in "*_~`>:")


def test_item_text_is_shown_literally(slack: FakeSlack, adapter: NotifyChannel) -> None:
    item = dataclasses.replace(FULL, title=MARKUP, reason=MARKUP, workspace=MARKUP)
    ref = adapter.send(ADDRESS, note(NotificationItem(workspace=MARKUP)))
    adapter.edit(ref, note(item, MARKUP))
    adapter.edit(ref, NotificationUpdate("n-42", f"{LINK}?q=*x*_y_~z~`w`>v"))
    assert _unfenced_markers(slack.calls[-1].params["text"]) == ""
    for call in slack.calls[1:-1]:
        assert call.params["parse"] == "none"
        assert "<" not in call.params["text"] and ">" not in call.params["text"]
        assert "&lt;https://evil.example|Open Sortyard" in call.params["text"]
        assert _unfenced_markers(call.params["text"]) == ""
        shown = call.params["text"].replace(FENCE, "")
        shown = shown.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        assert MARKUP in shown
        for block in json.loads(call.params["blocks"]):
            if block["type"] == "section":
                assert block["text"]["type"] == "plain_text"


def _as_shown(fallback: str) -> str:
    """The fallback text as a Slack client shows it: fences invisible, entities decoded."""
    shown = fallback.replace(FENCE, "")
    return shown.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def test_title_formatting_emoji_and_mentions_show_as_typed(
    slack: FakeSlack, adapter: NotifyChannel
) -> None:
    title = "*bold* :warning: <!here> <@U123> <#C0GENERAL>"
    ref = adapter.send(ADDRESS, SENT)
    adapter.edit(ref, note(dataclasses.replace(FULL, title=title), QUESTION))
    fallback = slack.calls[-1].params["text"]
    # Nothing Slack reads as markup survives in the fallback: no raw `<` or `>` (so no mention,
    # broadcast, channel link or URL), no unfenced mrkdwn marker or `:` (so no bold or emoji).
    assert "<" not in fallback and ">" not in fallback
    assert _unfenced_markers(fallback) == ""
    assert ":warning:" not in fallback and "*bold*" not in fallback
    # ... yet a reader sees the title exactly as typed.
    assert title in _as_shown(fallback)
    assert title in _as_shown(slack.shown(*where(ref))["text"])
    # The blocks carry it verbatim as plain_text with emoji off, which Slack renders literally.
    sections = [b for b in slack.shown(*where(ref))["blocks"] if b["type"] == "section"]
    assert any(title in b["text"]["text"] for b in sections)
    for block in sections:
        assert block["text"]["type"] == "plain_text"
        assert block["text"]["emoji"] is False


def test_block_kit_limits_hold(slack: FakeSlack, adapter: NotifyChannel) -> None:
    many = tuple(AnswerOption(f"a{i}", f"Answer {i}", "one_tap") for i in range(40))
    long_item = dataclasses.replace(FULL, title="T" * 3000, reason="R" * 7000)
    notification = dataclasses.replace(note(long_item, QUESTION), answers=many)
    ref = adapter.send(ADDRESS, dataclasses.replace(SENT, answers=many))
    assert len(slack.buttons(*where(ref))) == 40
    adapter.edit(ref, notification)
    assert slack.calls[-1].status == 200
    shown = slack.shown(*where(ref))
    assert all(len(b["elements"]) <= 25 for b in shown["blocks"] if b["type"] == "actions")
    assert all(len(b["text"]["text"]) <= 3000 for b in shown["blocks"] if b["type"] == "section")
    assert len(slack.buttons(*where(ref))) == 40
    text = "".join(b["text"]["text"] for b in shown["blocks"] if b["type"] == "section")
    assert "T" * 3000 in text and QUESTION in text


def test_a_long_reason_is_truncated_and_the_question_and_every_answer_kept(
    slack: FakeSlack, adapter: NotifyChannel
) -> None:
    many = tuple(AnswerOption(f"a{i}", f"Answer {i}", "one_tap") for i in range(40))
    long_item = dataclasses.replace(FULL, reason="R" * 147_000)
    notification = dataclasses.replace(note(long_item, QUESTION), answers=many)
    ref = adapter.send(ADDRESS, dataclasses.replace(SENT, answers=many))
    adapter.edit(ref, notification)
    assert slack.calls[-1].status == 200
    shown = slack.shown(*where(ref))
    assert len(shown["blocks"]) <= 50
    buttons = slack.buttons(*where(ref))
    assert [json.loads(b["value"])["a"] for b in buttons] == [f"a{i}" for i in range(40)]
    sections = [b["text"]["text"] for b in shown["blocks"] if b["type"] == "section"]
    assert all(len(t) <= 3000 for t in sections)
    text = "\n".join(sections)
    assert sections[-1] == QUESTION and FULL.title in text
    assert "truncated" in text and LINK in text and text.count("R") > 100_000


def test_a_fill_that_cannot_fit_fails_instead_of_dropping(
    slack: FakeSlack, adapter: NotifyChannel
) -> None:
    many = tuple(AnswerOption(f"a{i}", f"Answer {i}", "one_tap") for i in range(40))
    notification = dataclasses.replace(note(FULL, "Q" * 3000 * 48), answers=many)
    ref = adapter.send(ADDRESS, dataclasses.replace(SENT, answers=many))
    with pytest.raises(DeliveryFailed) as failed:
        adapter.edit(ref, notification)
    assert failed.value.retryable is False
    assert [c.method for c in slack.calls] == ["conversations.open", "chat.postMessage"]


def test_a_one_tap_value_is_sized_by_its_shortest_encoding(
    slack: FakeSlack, adapter: NotifyChannel
) -> None:
    # 1,950 characters as written; 11,700 if each were sent as a \\u escape.
    answer = AnswerOption("é" * 1950, "Oui", "one_tap")
    ref = adapter.send(ADDRESS, dataclasses.replace(SENT, answers=(answer,)))
    adapter.edit(ref, dataclasses.replace(note(FULL, QUESTION), answers=(answer,)))
    (button,) = slack.buttons(*where(ref))
    assert "url" not in button and json.loads(button["value"])["a"] == "é" * 1950


@pytest.mark.parametrize(
    "value",
    [
        f"{TEAM_ID}/{USER},U0BOB00001",
        f"{TEAM_ID}/{USER} U0BOB00001",
        f"{TEAM_ID}/C0CHANNEL1",
        "/U0A",
    ],
)
def test_one_user_per_address(slack: FakeSlack, adapter: NotifyChannel, value: str) -> None:
    with pytest.raises(DeliveryFailed) as failed:
        adapter.send(Address("slack", value), SENT)
    assert failed.value.retryable is False
    assert slack.calls == []


def test_a_non_dm_channel_is_never_posted_to(monkeypatch: pytest.MonkeyPatch) -> None:
    def group(handler: object) -> None:
        data = json.dumps({"ok": True, "channel": {"id": "G0GROUP0001"}}).encode()
        handler.send_response(200)  # type: ignore[attr-defined]
        handler.send_header("Content-Length", str(len(data)))  # type: ignore[attr-defined]
        handler.end_headers()  # type: ignore[attr-defined]
        handler.wfile.write(data)  # type: ignore[attr-defined]

    server = _Raw(group)
    try:
        with pytest.raises(DeliveryFailed):
            _against(server.base).send(ADDRESS, SENT)
        assert len(server.seen) == 1  # conversations.open only; no chat.postMessage
    finally:
        server.stop()


@pytest.mark.parametrize("timestamp", ["9" * 30, "99999999999", "0", "-5", "1e9"])
def test_out_of_range_timestamps_are_refused(
    slack: FakeSlack, adapter: NotifyChannel, timestamp: str
) -> None:
    channel, ts = _filled(slack, adapter)
    request = slack.press(channel, ts, "sortyard_answer_0", USER)
    headers = {**request.headers, "X-Slack-Request-Timestamp": timestamp}
    with pytest.raises(SignatureRefused):
        adapter.receive(dataclasses.replace(request, headers=headers))


@pytest.mark.parametrize(
    ("offset", "fresh"),
    [
        (dt.timedelta(seconds=300), True),  # 300.0 s old
        (dt.timedelta(seconds=300.5), False),  # 300.5 s old
        (dt.timedelta(seconds=-300.5), False),  # 300.5 s in the future
        (dt.timedelta(seconds=300, microseconds=1), False),
        (dt.timedelta(seconds=-300), True),
    ],
)
def test_freshness_boundary_keeps_the_fraction_of_a_second(
    slack: FakeSlack, adapter: NotifyChannel, offset: dt.timedelta, fresh: bool
) -> None:
    channel, ts = _filled(slack, adapter)
    signed_at = dt.datetime.now(dt.UTC).replace(microsecond=0)
    request = slack.press(channel, ts, "sortyard_answer_0", USER, at=signed_at)
    request = dataclasses.replace(request, received_at=signed_at + offset)
    if fresh:
        assert adapter.receive(request).interaction
    else:
        with pytest.raises(SignatureRefused):
            adapter.receive(request)
