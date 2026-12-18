"""Acceptance (SY-DEC-042 Build entry 5): the SMTP channel adapter, CASE 1-8, through the adapter
against the strict SMTP fake (tests/contracts/smtp)."""

from __future__ import annotations

import datetime as dt
import pathlib
import re
import smtplib
import ssl
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest

from sortyard.notify.adapters.email import EmailChannel
from sortyard.notify.loader import load_channels
from sortyard.notify.ports import (
    CONTENT_FREE_TEXT,
    Address,
    AnswerOption,
    DeliveryFailed,
    DeliveryRef,
    InboundRequest,
    Notification,
    NotificationItem,
    NotificationUpdate,
    NotInteractive,
)
from tests.contracts.smtp.fake_smtp import FakeSMTP

PASSWORD = "s3cret-pw"
SENDER = "Sortyard <notify@example.org>"
PREFERENCES = "https://sortyard.example.org/console/settings/notifications"
LINK = "https://sortyard.example.org/console/notify/n-1?n=n-1"
TO = Address("email", "owner@example.com")
URL = re.compile(r"https?://[^\s<>\"]+")


def settings(fake: FakeSMTP) -> dict[str, str]:
    return {
        "HOST": "localhost",
        "PORT": str(fake.port),
        "SECURITY": fake.security,
        "USER": "sortyard",
        "FROM": SENDER,
        "PREFERENCES_URL": PREFERENCES,
        "CAFILE": fake.cafile,
        "TIMEOUT": "5",
    }


def secret(name: str) -> bytes:
    assert name == "password"
    return PASSWORD.encode()


def notification(**overrides: object) -> Notification:
    fields: dict[str, object] = {
        "id": "n-1",
        "kind": "item",
        "item": NotificationItem(workspace="acme"),
        "question": "",
        "answers": (
            AnswerOption("approve", "Approve", "one_tap"),
            AnswerOption("reject", "Reject", "console"),
            AnswerOption("later", "Decide later", "one_tap"),
        ),
        "link": LINK,
        "expires": dt.datetime(2026, 12, 31, tzinfo=dt.UTC),
    }
    fields.update(overrides)
    return Notification(**fields)  # type: ignore[arg-type]


@pytest.fixture(params=["starttls"])
def fake(request: pytest.FixtureRequest) -> Iterator[FakeSMTP]:
    with FakeSMTP(security=request.param, password=PASSWORD, sender=SENDER) as server:
        yield server


def body(fake: FakeSMTP) -> str:
    (received,) = fake.messages
    part = received.message.get_body(("plain",))
    assert part is not None
    return str(part.get_content())


def test_case_1_starttls_send_delivers_one_message_with_its_headers(fake: FakeSMTP) -> None:
    ref = EmailChannel(settings(fake), secret).send(TO, notification())
    (received,) = fake.messages
    assert received.tls and received.authenticated_as == "sortyard"
    assert received.rcpt_to == [TO.value]
    message = received.message
    assert message["Message-ID"] == "<n-1@example.org>"
    assert message["Date"]
    assert str(message["From"]) == SENDER
    assert str(message["List-Unsubscribe"]).strip() == f"<{PREFERENCES}>"
    assert ref == DeliveryRef("email", "<n-1@example.org>")


def test_case_2_implicit_tls() -> None:
    with FakeSMTP(security="tls", password=PASSWORD, sender=SENDER) as server:
        ref = EmailChannel(settings(server), secret).send(TO, notification())
        (received,) = server.messages
        assert received.tls
        assert ref.ref == received.message["Message-ID"]


def test_case_3_one_link_per_answer_and_nothing_else(fake: FakeSMTP) -> None:
    EmailChannel(settings(fake), secret).send(TO, notification())
    text = body(fake)
    urls = URL.findall(text)
    assert len(urls) == 3
    for url, answer in zip(urls, ("approve", "reject", "later"), strict=True):
        parts = urlsplit(url)
        assert parts._replace(query="").geturl() == urlsplit(LINK)._replace(query="").geturl()
        assert parse_qs(parts.query) == {"n": ["n-1"], "answer": [answer]}
    for label in ("Approve", "Reject", "Decide later"):
        assert label in text
    assert "token" not in fake.messages[0].data.decode().lower()


def test_case_4_no_item_content_is_rendered(fake: FakeSMTP) -> None:
    item = NotificationItem(
        workspace="acme",
        project="secret-project",
        item_id="sy-hidden-item",
        title="Classified title",
        state="held",
        reason="Confidential reason",
    )
    EmailChannel(settings(fake), secret).send(
        TO, notification(item=item, question="Private question?")
    )
    raw = fake.messages[0].data.decode()
    text = body(fake)
    for content in ("secret-project", "sy-hidden-item", "Classified title", "Confidential reason"):
        assert content not in raw
    assert "Private question" not in raw
    assert CONTENT_FREE_TEXT in text and "acme" in text
    stripped = URL.sub("", text)
    for line in (CONTENT_FREE_TEXT, "Workspace: acme", "Approve:", "Reject:", "Decide later:"):
        stripped = stripped.replace(line, "")
    assert stripped.strip() == ""


def test_case_5_resend_uses_the_same_message_id(fake: FakeSMTP) -> None:
    channel = EmailChannel(settings(fake), secret)
    first = channel.send(TO, notification())
    second = channel.send(TO, notification())
    ids = [received.message["Message-ID"] for received in fake.messages]
    assert first == second and ids == [first.ref, first.ref]


@pytest.mark.parametrize(
    ("setup", "retryable"),
    [
        (lambda f: setattr(f, "rcpt_reply", "550 5.1.1 no such user"), False),
        (lambda f: setattr(f, "rcpt_reply", "451 4.3.0 try again later"), True),
        (lambda f: setattr(f, "drop_in_data", True), True),
        (lambda f: setattr(f, "auth_reply", f"535 5.7.8 bad credentials {PASSWORD}"), False),
    ],
    ids=["550-rcpt", "451-rcpt", "drop-mid-data", "535-auth"],
)
def test_case_6_failures(fake: FakeSMTP, setup: object, retryable: bool) -> None:
    setup(fake)  # type: ignore[operator]
    with pytest.raises(DeliveryFailed) as failed:
        EmailChannel(settings(fake), secret).send(TO, notification())
    assert failed.value.retryable is retryable
    assert PASSWORD not in failed.value.reason and PASSWORD not in str(failed.value)
    assert not fake.messages


def test_case_6_wrong_password_is_permanent_and_hidden(fake: FakeSMTP) -> None:
    with pytest.raises(DeliveryFailed) as failed:
        EmailChannel(settings(fake), lambda name: b"wrong-pw").send(TO, notification())
    assert failed.value.retryable is False
    assert "wrong-pw" not in str(failed.value)


def test_case_7_no_inbound_no_edit(fake: FakeSMTP) -> None:
    channel = EmailChannel(settings(fake), secret)
    assert channel.capabilities.inbound is False
    assert channel.capabilities.edit is False
    assert channel.capabilities.buttons is False
    with pytest.raises(NotInteractive):
        channel.receive(InboundRequest({}, b"", dt.datetime.now(dt.UTC)))
    with pytest.raises(DeliveryFailed) as failed:
        channel.edit(DeliveryRef("email", "<n-1@example.org>"), NotificationUpdate("n-1", LINK))
    assert failed.value.retryable is False


def test_case_8_loaded_by_its_entry_point(fake: FakeSMTP) -> None:
    environ = {"SORTYARD_NOTIFY_CHANNELS": "email"}
    environ.update({f"SORTYARD_NOTIFY_EMAIL_{k}": v for k, v in settings(fake).items()})
    channels = load_channels(environ, lambda channel: secret)
    channel = channels.enabled["email"]
    assert isinstance(channel, EmailChannel)
    channel.send(
        TO,
        notification(
            kind="bind", item=None, answers=(AnswerOption("confirm", "Confirm", "console"),)
        ),
    )
    assert len(fake.messages) == 1


@pytest.mark.parametrize(
    ("setup", "retryable"),
    [
        (lambda f: setattr(f, "ehlo_reply", "421 4.3.2 service not available"), True),
        (lambda f: setattr(f, "ehlo_reply", "554 5.7.1 go away"), False),
        (lambda f: setattr(f, "auth_reply", "454 4.7.0 temporary authentication failure"), True),
        (lambda f: setattr(f, "auth_reply", "535 5.7.8 authentication credentials invalid"), False),
    ],
    ids=["421-ehlo", "554-ehlo", "454-auth", "535-auth"],
)
def test_case_6_transient_replies_stay_retryable(
    fake: FakeSMTP, setup: object, retryable: bool
) -> None:
    setup(fake)  # type: ignore[operator]
    with pytest.raises(DeliveryFailed) as failed:
        EmailChannel(settings(fake), secret).send(TO, notification())
    assert failed.value.retryable is retryable
    assert PASSWORD not in str(failed.value)


def test_case_1_utf8_password_authenticates_and_a_wrong_one_is_permanent() -> None:
    password = "pässwörd-☃"
    with FakeSMTP(password=password, sender=SENDER) as server:
        EmailChannel(settings(server), lambda name: password.encode()).send(TO, notification())
        assert server.messages[0].authenticated_as == "sortyard"
        with pytest.raises(DeliveryFailed) as failed:
            EmailChannel(settings(server), lambda name: "wröng".encode()).send(TO, notification())
        assert failed.value.retryable is False and "wröng" not in str(failed.value)
        with pytest.raises(DeliveryFailed) as failed:
            EmailChannel(settings(server), lambda name: b"\xff\xfe").send(TO, notification())
        assert failed.value.retryable is False


def test_case_4_non_ascii_workspace_goes_7bit_without_8bitmime(fake: FakeSMTP) -> None:
    fake.eightbitmime = False
    EmailChannel(settings(fake), secret).send(
        TO, notification(item=NotificationItem(workspace="Café ☕"))
    )
    (received,) = fake.messages
    assert received.data.isascii()
    assert "Workspace: Café ☕" in body(fake)
    assert "Café ☕" in str(received.message["Subject"])


def test_case_1_long_preferences_url_is_literal_on_the_wire(fake: FakeSMTP) -> None:
    long_url = PREFERENCES + "?" + "&".join(f"k{i}=v{i}" for i in range(60))
    assert len(long_url) > 300
    EmailChannel({**settings(fake), "PREFERENCES_URL": long_url}, secret).send(TO, notification())
    (received,) = fake.messages
    assert f"\r\nList-Unsubscribe: <{long_url}>\r\n".encode() in received.data
    assert b"=?" not in received.data


def test_case_3_a_link_with_an_answer_gets_exactly_one(fake: FakeSMTP) -> None:
    EmailChannel(settings(fake), secret).send(TO, notification(link=LINK + "&answer=approve"))
    urls = URL.findall(body(fake))
    for url, answer in zip(urls, ("approve", "reject", "later"), strict=True):
        assert parse_qs(urlsplit(url).query) == {"n": ["n-1"], "answer": [answer]}


@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("MAIL WRONG:<notify@example.org>", 501),
        ("MAIL <notify@example.org>", 501),
        ("MAIL FROM:notify@example.org", 501),
        ("RCPT WRONG:<owner@example.com>", 501),
        ("RCPT owner@example.com", 501),
        ("MAIL FROM:<not-a-mailbox>", 501),
        ("MAIL FROM:<@example.org>", 501),
        ("MAIL FROM:<notify@>", 501),
        ("MAIL FROM:<>", 501),
        ("RCPT TO:<owner>", 501),
        ("RCPT TO:<owner@exa mple.com>", 501),
        ("RCPT TO:<owner@@example.com>", 501),
        ("RCPT TO:<owner..x@example.com>", 501),
        ("RCPT TO:<owner@-example.com>", 501),
        ("RCPT TO:<>", 501),
        ("RCPT TO:<owner@example.com>", 250),
        ('RCPT TO:<"owner.x"@example.com>', 250),
        ("RCPT TO:<owner@[127.0.0.1]>", 250),
    ],
)
def test_the_fake_refuses_a_malformed_envelope(fake: FakeSMTP, command: str, code: int) -> None:
    client = smtplib.SMTP("localhost", fake.port, timeout=5)
    try:
        client.ehlo()
        client.starttls(context=ssl.create_default_context(cafile=fake.cafile))
        client.ehlo()
        client.login("sortyard", PASSWORD)
        if command.startswith("RCPT"):
            assert client.docmd("MAIL", "FROM:<notify@example.org>")[0] == 250
        verb, _, arg = command.partition(" ")
        assert client.docmd(verb, arg)[0] == code
        assert client.noop()[0] == 250
    finally:
        client.close()
    assert not fake.messages


def test_case_4_unicode_body_lines_are_encoded_at_most_76_characters() -> None:
    long_workspace = "Café ☕ " + "Ünïcödé-wörkspace " * 12
    for workspace in ("Café ☕", long_workspace):
        with FakeSMTP(password=PASSWORD, sender=SENDER) as server:
            server.eightbitmime = False
            EmailChannel(settings(server), secret).send(
                TO, notification(item=NotificationItem(workspace=workspace))
            )
            (received,) = server.messages
            assert received.data.isascii()
            head, _, encoded = received.data.partition(b"\r\n\r\n")
            assert re.search(
                rb"^Content-Transfer-Encoding: (quoted-printable|base64)\r?$",
                head,
                re.IGNORECASE | re.MULTILINE,
            )
            assert all(len(line) <= 76 for line in encoded.split(b"\r\n"))
            assert f"Workspace: {workspace}" in body(server)
            assert f"<{PREFERENCES}>" in head.decode()


def test_case_1_a_950_character_preferences_url_is_accepted_and_literal(fake: FakeSMTP) -> None:
    url = PREFERENCES + "?pad=" + "x" * (950 - len(PREFERENCES) - len("?pad="))
    assert len(url) == 950
    EmailChannel({**settings(fake), "PREFERENCES_URL": url}, secret).send(TO, notification())
    (received,) = fake.messages
    assert f"\r\nList-Unsubscribe: <{url}>\r\n".encode() in received.data
    line_fits = PREFERENCES + "?pad=" + "x" * (978 - len(PREFERENCES) - len("?pad="))
    assert len(f"List-Unsubscribe: <{line_fits}>") == 998
    EmailChannel({**settings(fake), "PREFERENCES_URL": line_fits}, secret)
    with pytest.raises(ValueError):
        EmailChannel({**settings(fake), "PREFERENCES_URL": line_fits + "x"}, secret)


def test_case_3_answer_links_keep_the_query_bytes_but_answer() -> None:
    from sortyard.notify.adapters.email import answer_link

    link = "https://sortyard.example.org/console/bind?t=%A3%ff&x=a+b&answer=old&ans%77er=x#f"
    assert answer_link(link, "confirm") == (
        "https://sortyard.example.org/console/bind?t=%A3%ff&x=a+b&answer=confirm#f"
    )
    assert answer_link("https://h.example/p", "a b") == "https://h.example/p?answer=a%20b"
    assert (
        answer_link("https://h.example/p?t=%A3&&x=a+b&answer=old", "confirm")
        == "https://h.example/p?t=%A3&&x=a+b&answer=confirm"
    )


def test_case_3_an_opaque_query_value_reaches_the_message_unchanged(fake: FakeSMTP) -> None:
    link = LINK + "&t=%A3"
    EmailChannel(settings(fake), secret).send(TO, notification(link=link))
    urls = URL.findall(body(fake))
    assert urls == [f"{link}&answer={answer}" for answer in ("approve", "reject", "later")]


@pytest.mark.parametrize("mechanism", ["PLAIN", "LOGIN"])
def test_case_1_long_credentials_authenticate_by_challenge(mechanism: str) -> None:
    user, password = "u" * 255, "p" * 255
    with FakeSMTP(user=user, password=password, sender=SENDER) as server:
        server.auth_mechanisms = mechanism
        channel = EmailChannel({**settings(server), "USER": user}, lambda name: password.encode())
        channel.send(TO, notification())
        assert server.messages[0].authenticated_as == user
        commands = [line for line in server.command_lines if line[:5].upper() == b"AUTH "]
        assert commands and all(len(line) <= 512 for line in commands)


def test_the_fake_refuses_a_command_line_over_512_octets(fake: FakeSMTP) -> None:
    client = smtplib.SMTP("localhost", fake.port, timeout=5)
    try:
        client.ehlo()
        assert client.docmd("NOOP", "x" * 600)[0] == 500
    finally:
        client.close()


@pytest.mark.parametrize("reply", ["503 5.5.1 already authenticated", "503 bad sequence"])
def test_case_6_a_503_to_auth_is_a_permanent_refusal(fake: FakeSMTP, reply: str) -> None:
    fake.auth_reply = reply
    with pytest.raises(DeliveryFailed) as failed:
        EmailChannel(settings(fake), secret).send(TO, notification())
    assert failed.value.retryable is False
    assert not fake.messages


def test_case_4_encoded_headers_fold_to_75_character_words() -> None:
    long_workspace = "Café ☕ " + "Ünïcödé-wörkspace " * 12
    url = PREFERENCES + "?pad=" + "x" * (950 - len(PREFERENCES) - len("?pad="))
    sender = "Sörtyard ☃ Notifications Team Of The Long Display Name Ünïcödé <notify@example.org>"
    with FakeSMTP(password=PASSWORD, sender=sender) as server:
        EmailChannel(
            {**settings(server), "FROM": server.sender, "PREFERENCES_URL": url}, secret
        ).send(TO, notification(item=NotificationItem(workspace=long_workspace)))
        (received,) = server.messages
        head = received.data.partition(b"\r\n\r\n")[0]
        words = re.findall(rb"=\?[^?\s]+\?[BbQq]\?[^?\s]*\?=", head)
        assert words and all(len(word) <= 75 for word in words)
        assert long_workspace in str(received.message["Subject"])
        assert f"\r\nList-Unsubscribe: <{url}>\r\n".encode() in received.data


def test_case_7_preflight_failures_are_delivery_failed(fake: FakeSMTP, tmp_path) -> None:  # type: ignore[no-untyped-def]
    def unreadable(name: str) -> bytes:
        raise PermissionError("/var/run/secrets/password")

    with pytest.raises(DeliveryFailed) as failed:
        EmailChannel(settings(fake), unreadable).send(TO, notification())
    assert failed.value.retryable is False
    cafile = tmp_path / "ca.pem"
    cafile.write_bytes(pathlib.Path(fake.cafile).read_bytes())
    channel = EmailChannel({**settings(fake), "CAFILE": str(cafile)}, secret)
    cafile.unlink()
    with pytest.raises(DeliveryFailed) as failed:
        channel.send(TO, notification())
    assert failed.value.retryable is False
    with pytest.raises(ValueError):
        EmailChannel({**settings(fake), "CAFILE": str(cafile)}, secret)
    with pytest.raises(DeliveryFailed) as failed:
        EmailChannel(settings(fake), secret).send(
            Address("email", "a@b\r\nBcc: x@y"), notification()
        )
    assert failed.value.retryable is False
    assert not fake.messages


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("Message-ID", "not-an-id"),
        ("Message-ID", "<no-at-sign>"),
        ("Date", "yesterday"),
        ("Date", "Thu, 17 Dec 2026 25:00:00 +0000"),
        ("Date", "Mon, 30 Feb 2026 07:00:00 +0000"),
        ("Date", "31 Apr 2026 07:00 GMT"),
        ("List-Unsubscribe", "<bogus>"),
        ("List-Unsubscribe", "https://example.org/no-brackets"),
        ("List-Unsubscribe", "<https://example.org:port/prefs>"),
        ("List-Unsubscribe", "<https://[::1/prefs>"),
        ("Subject", "=?utf-8?q?" + "a" * 80 + "?="),
    ],
)
def test_the_fake_refuses_malformed_required_headers(
    fake: FakeSMTP, header: str, value: str
) -> None:
    headers = {
        "Message-ID": "<n-1@example.org>",
        "Date": "Thu, 17 Dec 2026 07:00:00 +0000",
        "From": SENDER,
        "List-Unsubscribe": f"<{PREFERENCES}>",
        "Subject": "s",
        header: value,
    }
    data = "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\nbody\r\n"
    assert fake.check(data.encode())
    good = {
        **headers,
        header: {
            "Message-ID": "<n-1@example.org>",
            "Date": "17 Dec 2026 07:00 GMT",
            "List-Unsubscribe": "<mailto:leave@example.org>",
            "Subject": "=?utf-8?q?caf=C3=A9?=",
        }[header],
    }
    assert (
        fake.check(("".join(f"{k}: {v}\r\n" for k, v in good.items()) + "\r\nb\r\n").encode()) == ""
    )


@pytest.mark.parametrize(
    "path", ['"first last"@example.org', '"a<b>c"@example.org', '"q\\"x"@example.org']
)
def test_the_fake_accepts_a_quoted_local_part_with_spaces(fake: FakeSMTP, path: str) -> None:
    client = smtplib.SMTP("localhost", fake.port, timeout=5)
    try:
        client.ehlo()
        client.starttls(context=ssl.create_default_context(cafile=fake.cafile))
        client.ehlo()
        client.login("sortyard", PASSWORD)
        assert client.docmd("MAIL", f"FROM:<{path}>")[0] == 250
        assert client.docmd("RCPT", f"TO:<{path}> NOTIFY=NEVER")[0] == 250
        assert client.docmd("RCPT", 'TO:<"open@example.org>')[0] == 501
    finally:
        client.close()


@pytest.mark.parametrize(
    ("date", "url"),
    [
        ("Mon, 30 Feb 2026 07:00:00 +0000", PREFERENCES),
        ("Thu, 17 Dec 2026 07:00:00 +0000", "https://[::1/prefs"),
        ("Thu, 17 Dec 2026 07:00:00 +0000", "https://example.org:99999999/prefs"),
    ],
)
def test_the_fake_answers_554_in_data_and_keeps_the_session(
    fake: FakeSMTP, date: str, url: str
) -> None:
    client = smtplib.SMTP("localhost", fake.port, timeout=5)
    try:
        client.ehlo()
        client.starttls(context=ssl.create_default_context(cafile=fake.cafile))
        client.ehlo()
        client.login(fake.user, PASSWORD)
        data = (
            f"Message-ID: <n-1@example.org>\r\nDate: {date}\r\nFrom: {SENDER}\r\n"
            f"List-Unsubscribe: <{url}>\r\nSubject: s\r\n\r\nbody\r\n"
        )
        with pytest.raises(smtplib.SMTPDataError) as refused:
            client.sendmail("notify@example.org", [TO.value], data)
        assert refused.value.smtp_code == 554
        assert client.noop()[0] == 250
    finally:
        client.close()
    assert not fake.messages


# sy-notify-smtp-fake-strict: the strict fake answers the way a conforming relay does.


def _signed_in(fake: FakeSMTP) -> smtplib.SMTP:
    client = smtplib.SMTP("localhost", fake.port, timeout=5)
    client.ehlo()
    client.starttls(context=ssl.create_default_context(cafile=fake.cafile))
    client.ehlo()
    client.login(fake.user, PASSWORD)
    return client


@pytest.mark.parametrize("arg", ["WRONG:<owner@example.com>", "TO<owner@example.com>", ""])
def test_strict_case_1_a_malformed_rcpt_is_501_even_with_a_set_rcpt_reply(
    fake: FakeSMTP, arg: str
) -> None:
    fake.rcpt_reply = "250 ok"
    client = _signed_in(fake)
    try:
        assert client.docmd("MAIL", "WRONG:<notify@example.org>")[0] == 501
        assert client.docmd("MAIL", "FROM<notify@example.org>")[0] == 501
        assert client.docmd("MAIL", "FROM:<notify@example.org>")[0] == 250
        assert client.docmd("RCPT", arg)[0] == 501
        assert client.docmd("DATA")[0] == 503
    finally:
        client.close()
    assert not fake.messages


GOOD_HEAD = (
    "Message-ID: <n-1@example.org>\r\nDate: Thu, 17 Dec 2026 07:00:00 +0000\r\n"
    f"From: {SENDER}\r\nList-Unsubscribe: <{PREFERENCES}>\r\nSubject: s\r\n"
)


@pytest.mark.parametrize(
    "head",
    [
        GOOD_HEAD + "Message-ID: not-an-id\r\n",
        GOOD_HEAD + "Date: yesterday\r\n",
        GOOD_HEAD + "List-Unsubscribe: https://example.org/no-brackets\r\n",
        GOOD_HEAD.replace(f"<{PREFERENCES}>\r\n", f"<{PREFERENCES}>\r\n trailing\r\n"),
        GOOD_HEAD.replace("Thu, 17 Dec", "Mon, 17 Dec"),
    ],
    ids=["second-message-id", "second-date", "second-unsubscribe", "folded-unsubscribe", "weekday"],
)
def test_strict_case_2_a_malformed_message_is_refused_before_queueing(
    fake: FakeSMTP, head: str
) -> None:
    client = _signed_in(fake)
    try:
        with pytest.raises(smtplib.SMTPDataError) as refused:
            client.sendmail("notify@example.org", [TO.value], head + "\r\nbody\r\n")
        assert refused.value.smtp_code == 554
        # The well-formed message is accepted on the same session.
        client.sendmail("notify@example.org", [TO.value], GOOD_HEAD + "\r\nbody\r\n")
    finally:
        client.close()
    assert len(fake.messages) == 1


@pytest.mark.parametrize("security", ["starttls", "tls"])
def test_strict_case_3_sortyards_own_email_passes_the_stricter_fake(security: str) -> None:
    with FakeSMTP(security=security) as fake:
        channel = EmailChannel(settings(fake), secret)
        channel.send(TO, notification())
        channel.send(TO, notification(item=None, answers=()))
    assert len(fake.messages) == 2
    for received in fake.messages:
        assert fake.check(received.data) == ""


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("Message-ID", "not-an-id"),
        ("Message-ID", "<no-at-sign>"),
        ("Message-ID", "\v<n-1@example.org>"),
        ("Message-ID", "<n-1@example.org>\f"),
        ("Date", "yesterday"),
        ("Date", "Thu, 17 Dec 2026 07:00:00 +0060"),
        ("Date", "Thu, 17 Dec 2026 07:00:00 -0099"),
        ("Date", "17 Dec 1899 07:00:00 +0000"),
        ("Date", "\vThu, 17 Dec 2026 07:00:00 +0000"),
        ("List-Unsubscribe", "https://example.org/no-brackets"),
        ("List-Unsubscribe", "<https://example.org/%ZZ>"),
        ("List-Unsubscribe", "<https://example.org/%4>"),
        ("List-Unsubscribe", '<https://example.org/a"b>'),
        ("List-Unsubscribe", "<mailto:leave@example.org?subject=%G1>"),
    ],
)
def test_strict_case_2_a_malformed_single_field_gets_554_in_data_and_queues_nothing(
    fake: FakeSMTP, header: str, value: str
) -> None:
    # The malformed value is the message's only such field, sent through SMTP DATA.
    head = GOOD_HEAD.replace(
        next(line for line in GOOD_HEAD.split("\r\n") if line.startswith(header + ":")),
        f"{header}: {value}",
    )
    assert head.count(f"{header}:") == 1 and value in head
    client = _signed_in(fake)
    try:
        with pytest.raises(smtplib.SMTPDataError) as refused:
            client.sendmail("notify@example.org", [TO.value], head + "\r\nbody\r\n")
        assert refused.value.smtp_code == 554
    finally:
        client.close()
    assert not fake.messages


# sy-notify-email-wire-correct: the three review findings left open on #428, CASE 1-3.


def test_wire_case_1_cafe_goes_7bit_without_8bitmime_and_decodes(fake: FakeSMTP) -> None:
    fake.eightbitmime = False
    EmailChannel(settings(fake), secret).send(TO, notification(item=NotificationItem("Café")))
    (received,) = fake.messages
    assert received.data.isascii()
    head, _, _ = received.data.partition(b"\r\n\r\n")
    assert re.search(
        rb"^Content-Transfer-Encoding: (quoted-printable|base64)\r?$",
        head,
        re.IGNORECASE | re.MULTILINE,
    )
    assert "Workspace: Café" in body(fake)


def test_wire_case_2_a_long_url_shaped_like_an_encoded_word_stays_literal(
    fake: FakeSMTP,
) -> None:
    # A query that looks like an RFC 2047 encoded word must not be decoded or re-encoded.
    url = PREFERENCES + "?t=" + "a" * 80 + "&s==?utf-8?q?x?=&b=%3D%3F"
    assert len(url) > 76
    EmailChannel({**settings(fake), "PREFERENCES_URL": url}, secret).send(TO, notification())
    (received,) = fake.messages
    head, _, _ = received.data.partition(b"\r\n\r\n")
    (line,) = [h for h in head.split(b"\r\n") if h.lower().startswith(b"list-unsubscribe:")]
    assert line == f"List-Unsubscribe: <{url}>".encode()


def test_wire_case_3_answer_link_keeps_an_opaque_value_byte_for_byte(fake: FakeSMTP) -> None:
    link = LINK + "&t=%A3&answer=old"
    EmailChannel(settings(fake), secret).send(TO, notification(link=link))
    urls = URL.findall(body(fake))
    assert urls == [f"{LINK}&t=%A3&answer={a}" for a in ("approve", "reject", "later")]
