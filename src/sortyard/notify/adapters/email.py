"""The SMTP channel adapter (SY-DEC-042 Build entry 5), entry point `email`.

Standard library only (`smtplib`, `ssl`, `email`). Settings (`SORTYARD_NOTIFY_EMAIL_*`):
HOST, PORT, SECURITY (`starttls` or `tls`), USER, FROM, PREFERENCES_URL, and optionally CAFILE
(a CA bundle to trust in place of the system's) and TIMEOUT (seconds, default 30). The password
is `secret("password")`.

Email establishes no acting identity ((1).2): no buttons, no inbound, no edit. A `send` shows
only `CONTENT_FREE_TEXT`, the workspace name and one console link per answer
(`notification.link` with `answer=<answer>` added); never the item's project, id, title, state,
reason or question ((2).5). The Message-ID is `<notification.id@<FROM's domain>>`, the same on a
resend of the same notification.
"""

from __future__ import annotations

import email.utils
import smtplib
import ssl
from collections.abc import Mapping
from email.message import EmailMessage
from typing import ClassVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sortyard.notify.ports import (
    CONTENT_FREE_TEXT,
    Address,
    Answer,
    ChannelCapabilities,
    DeliveryFailed,
    DeliveryRef,
    InboundRequest,
    Notification,
    NotificationUpdate,
    NotInteractive,
    SecretReader,
)

CHANNEL = "email"
SECURITIES = ("starttls", "tls")
REQUIRED = ("HOST", "PORT", "SECURITY", "USER", "FROM", "PREFERENCES_URL")


class EmailConfigError(ValueError):
    """The adapter's settings are incomplete or malformed."""


def answer_link(link: str, answer: str) -> str:
    """`link` with `answer=<answer>` added to its query."""
    parts = urlsplit(link)
    query = [*parse_qsl(parts.query, keep_blank_values=True), ("answer", answer)]
    return urlunsplit(parts._replace(query=urlencode(query)))


class EmailChannel:
    capabilities: ClassVar[ChannelCapabilities] = ChannelCapabilities(
        buttons=False, inbound=False, edit=False
    )

    def __init__(self, settings: Mapping[str, str], secret: SecretReader) -> None:
        missing = [name for name in REQUIRED if not settings.get(name)]
        if missing:
            raise EmailConfigError(f"email channel settings missing: {', '.join(missing)}")
        self.host = settings["HOST"]
        try:
            self.port = int(settings["PORT"])
            self.timeout = float(settings.get("TIMEOUT", "30"))
        except ValueError:
            raise EmailConfigError("email channel PORT and TIMEOUT must be numbers") from None
        self.security = settings["SECURITY"].lower()
        if self.security not in SECURITIES:
            raise EmailConfigError(f"email channel SECURITY must be one of {', '.join(SECURITIES)}")
        self.user = settings["USER"]
        self.sender = settings["FROM"]
        _, address = email.utils.parseaddr(self.sender)
        if "@" not in address:
            raise EmailConfigError("email channel FROM must be an email address")
        self.domain = address.rsplit("@", 1)[1]
        self.envelope_from = address
        self.preferences_url = settings["PREFERENCES_URL"]
        self.cafile = settings.get("CAFILE") or None
        self._secret = secret

    def message_id(self, notification: Notification) -> str:
        return f"<{notification.id}@{self.domain}>"

    def render(self, address: Address, notification: Notification) -> EmailMessage:
        workspace = notification.item.workspace if notification.item is not None else ""
        lines = [CONTENT_FREE_TEXT, ""]
        if workspace:
            lines += [f"Workspace: {workspace}", ""]
        for option in notification.answers:
            # Every answer is a console link, whatever its mode: no action token ((2).5).
            lines.append(f"{option.label}: {answer_link(notification.link, option.answer)}")
        message = EmailMessage()
        message["Message-ID"] = self.message_id(notification)
        message["Date"] = email.utils.formatdate(localtime=False, usegmt=True)
        message["From"] = self.sender
        message["To"] = address.value
        message["Subject"] = (
            f"{CONTENT_FREE_TEXT} ({workspace})" if workspace else CONTENT_FREE_TEXT
        )
        message["List-Unsubscribe"] = f"<{self.preferences_url}>"
        message.set_content("\n".join(lines) + "\n")
        return message

    def _failed(self, reason: str, retryable: bool, password: str) -> DeliveryFailed:
        if password:
            reason = reason.replace(password, "***")
        return DeliveryFailed(reason, retryable)

    def send(self, address: Address, notification: Notification) -> DeliveryRef:
        message = self.render(address, notification)
        password = self._secret("password").decode()
        context = ssl.create_default_context(cafile=self.cafile)
        try:
            client: smtplib.SMTP
            if self.security == "tls":
                client = smtplib.SMTP_SSL(
                    self.host, self.port, timeout=self.timeout, context=context
                )
            else:
                client = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            try:
                client.ehlo()
                if self.security == "starttls":
                    client.starttls(context=context)
                    client.ehlo()
                try:
                    client.login(self.user, password)
                except smtplib.SMTPAuthenticationError as refused:
                    raise self._failed(
                        f"SMTP authentication refused ({refused.smtp_code})", False, password
                    ) from None
                client.send_message(message, from_addr=self.envelope_from, to_addrs=[address.value])
            finally:
                try:
                    client.quit()
                except (smtplib.SMTPException, OSError):
                    client.close()
        except DeliveryFailed:
            raise
        except smtplib.SMTPRecipientsRefused as refused:
            codes = [code for code, _ in refused.recipients.values()]
            code = max(codes) if codes else 550
            raise self._failed(
                f"SMTP refused the recipient ({code})", code < 500, password
            ) from None
        except smtplib.SMTPResponseException as refused:
            code = refused.smtp_code
            raise self._failed(f"SMTP refused the message ({code})", code < 500, password) from None
        except smtplib.SMTPServerDisconnected:
            raise self._failed("SMTP connection dropped", True, password) from None
        except smtplib.SMTPNotSupportedError:
            raise self._failed("SMTP server lacks STARTTLS or AUTH", False, password) from None
        except ssl.SSLCertVerificationError:
            raise self._failed("SMTP server certificate not trusted", False, password) from None
        except (smtplib.SMTPException, OSError) as failure:
            raise self._failed(
                f"SMTP delivery failed ({type(failure).__name__})", True, password
            ) from None
        return DeliveryRef(CHANNEL, message["Message-ID"])

    def receive(self, request: InboundRequest) -> Answer:
        raise NotInteractive("email has no inbound: answers come through the console")

    def edit(self, ref: DeliveryRef, update: NotificationUpdate | Notification) -> None:
        raise DeliveryFailed("an email cannot be edited once sent", retryable=False)
