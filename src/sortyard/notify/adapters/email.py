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

import base64
import email.policy
import email.utils
import smtplib
import ssl
from collections.abc import Mapping
from email.message import EmailMessage
from typing import ClassVar
from urllib.parse import quote, unquote, urlsplit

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
# 7-bit safe on the wire whatever the relay advertises (RFC 6152: no 8BITMIME needed): a body
# that is not ASCII goes quoted-printable or base64, a header that is not ASCII as encoded words.
# Three line policies: an encoded body line is at most 76 characters (RFC 2045 6.7 and 6.8);
# every header folds at 76 (a continuation line is a space and at most one encoded word, and
# Python's folder fills the line, so an encoded word stays within 75, RFC 2047 2); only the literal
# List-Unsubscribe header folds past RFC 5322's 998 alone, so its URL stays literal (RFC 2369).
HEADER_LINE = 998
UNSUBSCRIBE = "List-Unsubscribe"
LITERAL_POLICY = email.policy.SMTP.clone(cte_type="7bit", max_line_length=HEADER_LINE)


ENCODED_WORD = 75


def encoded_words(text: str, first: int = ENCODED_WORD) -> list[str]:
    """`text` as RFC 2047 B encoded words, none longer than 75 (the first at most `first`)."""

    def word(chunk: str) -> str:
        return f"=?utf-8?b?{base64.b64encode(chunk.encode('utf-8')).decode('ascii')}?="

    words: list[str] = []
    chunk = ""
    for character in text:
        limit = first if not words else ENCODED_WORD
        if chunk and len(word(chunk + character)) > limit:
            words.append(word(chunk))
            chunk = ""
        chunk += character
    words.append(word(chunk))
    return words


class _HeaderPolicy(email.policy.EmailPolicy):
    """Folds every header at `max_line_length` except List-Unsubscribe, kept literal to 998."""

    def header_store_parse(self, name: str, value: object) -> tuple[str, object]:
        # List-Unsubscribe is stored as given, never parsed: the library's unstructured parser
        # decodes anything shaped like an encoded word (`=?utf-8?q?x?=`), which would alter
        # the URL. `_is_header_url` already bounds it to one printable ASCII line.
        if name.lower() == UNSUBSCRIBE.lower() and isinstance(value, str):
            return (name, value)
        return super().header_store_parse(name, value)

    def _fold(self, name: str, value: object, refold_binary: bool = False) -> str:
        if name.lower() == UNSUBSCRIBE.lower():
            if (
                isinstance(value, str)
                and value.isascii()
                and value.isprintable()
                and len(f"{name}: {value}") <= HEADER_LINE
            ):
                return f"{name}: {value}{self.linesep}"
            return str(LITERAL_POLICY._fold(name, value, refold_binary))  # type: ignore[attr-defined]
        if name.lower() == "subject" and not str(value).isascii():
            # Encoded here: the library's folder drops the space at a word boundary between
            # adjacent encoded words. Each word is whole UTF-8 characters, at most 75 long.
            lines = encoded_words(str(value), first=75 - len(f"{name}: ") + 1)
            return f"{name}: " + f"{self.linesep} ".join(lines) + self.linesep
        return str(super()._fold(name, value, refold_binary))  # type: ignore[misc]


POLICY = _HeaderPolicy(linesep="\r\n", cte_type="7bit", max_line_length=76)
BODY_POLICY = POLICY.clone(max_line_length=76)
# RFC 5321 4.5.3.1.4: a command line is at most 512 octets with its CRLF; an AUTH whose initial
# response would pass that sends it after the 334 challenge instead (RFC 4954 4).
COMMAND_LINE = 512 - 2
# The longest URL whose literal "List-Unsubscribe: <URL>" line fits RFC 5322's 998 characters.
MAX_URL = HEADER_LINE - len(f"{UNSUBSCRIBE}: <>")


def _is_header_url(url: str) -> bool:
    return (
        0 < len(url) <= MAX_URL
        and url.isascii()
        and url.isprintable()
        and not any(c in url for c in " <>")
        and urlsplit(url).scheme in ("http", "https")
    )


def retryable(code: int) -> bool:
    """A 4xx reply (or no parsable reply) is transient; a 5xx is permanent (RFC 5321 4.2.1)."""
    return code < 500


class EmailConfigError(ValueError):
    """The adapter's settings are incomplete or malformed."""


def answer_link(link: str, answer: str) -> str:
    """`link` with exactly one `answer=<answer>` in its query. Only the answer field's value
    changes: every other byte of the link (an opaque `%A3`, a `+`, empty `&&` segments, the
    fragment) stays as given. The first field named `answer` takes the new value in place; any
    further `answer` field is dropped; with none, `answer=<answer>` is appended."""
    field_new = "answer=" + quote(answer, safe="")
    rest, hash_, fragment = link.partition("#")
    base, question, query = rest.partition("?")
    fields = query.split("&") if question and query else []
    out: list[str] = []
    placed = False
    for field in fields:
        if unquote(field.partition("=")[0].replace("+", " ")) == "answer":
            if not placed:
                out.append(field_new)
                placed = True
            continue
        out.append(field)
    if not placed:
        out.append(field_new)
    return base + "?" + "&".join(out) + hash_ + fragment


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
        if not _is_header_url(self.preferences_url):
            raise EmailConfigError(
                f"email channel PREFERENCES_URL must be an http(s) ASCII URL of at most {MAX_URL}"
                " characters (its List-Unsubscribe line fits 998)"
            )
        self.cafile = settings.get("CAFILE") or None
        self._secret = secret
        # A CA bundle that cannot be read is a configuration error, surfaced at load, before
        # any delivery is claimed; send still reports one that goes away later as DeliveryFailed.
        try:
            self._context()
        except (OSError, ValueError) as unreadable:
            raise EmailConfigError(
                f"email channel CAFILE cannot be loaded ({type(unreadable).__name__})"
            ) from None

    def _context(self) -> ssl.SSLContext:
        return ssl.create_default_context(cafile=self.cafile)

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
        message = EmailMessage(policy=POLICY)
        message["Message-ID"] = self.message_id(notification)
        message["Date"] = email.utils.formatdate(localtime=False, usegmt=True)
        message["From"] = self.sender
        message["To"] = address.value
        message["Subject"] = (
            f"{CONTENT_FREE_TEXT} ({workspace})" if workspace else CONTENT_FREE_TEXT
        )
        message[UNSUBSCRIBE] = f"<{self.preferences_url}>"
        # The body is encoded under the 76-column policy; the headers are then generated under
        # the 998 one (smtplib serialises with the message's policy).
        message.policy = BODY_POLICY
        message.set_content("\n".join(lines) + "\n")
        message.policy = POLICY
        return message

    def _failed(self, reason: str, retryable: bool, password: str) -> DeliveryFailed:
        if password:
            reason = reason.replace(password, "***")
        return DeliveryFailed(reason, retryable)

    def send(self, address: Address, notification: Notification) -> DeliveryRef:
        # Every failure before the SMTP dialogue (an unrenderable message, a password the secret
        # reader cannot give, a CA bundle gone unreadable) is a DeliveryFailed, never a raw
        # exception the dispatcher would take as ambiguous. Nothing was sent: none is retryable
        # by itself, so each is permanent and names only its kind (never the secret's text).
        try:
            message = self.render(address, notification)
        except Exception as failure:
            raise DeliveryFailed(
                f"email message cannot be rendered ({type(failure).__name__})", retryable=False
            ) from None
        try:
            password = self._secret("password").decode("utf-8")
        except UnicodeDecodeError:
            raise DeliveryFailed("SMTP password is not valid UTF-8", retryable=False) from None
        except Exception as failure:
            raise DeliveryFailed(
                f"SMTP password cannot be read ({type(failure).__name__})", retryable=False
            ) from None
        try:
            context = self._context()
        except (OSError, ValueError) as failure:
            raise DeliveryFailed(
                f"SMTP CA bundle cannot be loaded ({type(failure).__name__})", retryable=False
            ) from None
        try:
            client: smtplib.SMTP
            if self.security == "tls":
                client = smtplib.SMTP_SSL(
                    self.host, self.port, timeout=self.timeout, context=context
                )
            else:
                client = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            try:
                self._ehlo(client)
                if self.security == "starttls":
                    client.starttls(context=context)
                    self._ehlo(client)
                self._authenticate(client, password)
                client.send_message(message, from_addr=self.envelope_from, to_addrs=[address.value])
            finally:
                try:
                    client.quit()
                except (smtplib.SMTPException, OSError):
                    client.close()
        except DeliveryFailed:
            raise
        except smtplib.SMTPAuthenticationError as refused:
            code = refused.smtp_code
            raise self._failed(
                f"SMTP authentication refused ({code})", retryable(code), password
            ) from None
        except smtplib.SMTPRecipientsRefused as refused:
            codes = [code for code, _ in refused.recipients.values()]
            code = max(codes) if codes else 550
            raise self._failed(
                f"SMTP refused the recipient ({code})", retryable(code), password
            ) from None
        except smtplib.SMTPResponseException as refused:
            code = refused.smtp_code
            raise self._failed(
                f"SMTP refused the message ({code})", retryable(code), password
            ) from None
        except smtplib.SMTPServerDisconnected:
            raise self._failed("SMTP connection dropped", True, password) from None
        except smtplib.SMTPNotSupportedError:
            raise self._failed("SMTP server lacks STARTTLS or AUTH", False, password) from None
        except UnicodeError:
            raise self._failed(
                "SMTP delivery failed (a value is not encodable)", False, password
            ) from None
        except ssl.SSLCertVerificationError:
            raise self._failed("SMTP server certificate not trusted", False, password) from None
        except (smtplib.SMTPException, OSError) as failure:
            raise self._failed(
                f"SMTP delivery failed ({type(failure).__name__})", True, password
            ) from None
        except Exception as failure:
            # Any other failure in the dialogue still goes through the DeliveryFailed contract.
            raise self._failed(
                f"SMTP delivery failed ({type(failure).__name__})", False, password
            ) from None
        return DeliveryRef(CHANNEL, message["Message-ID"])

    @staticmethod
    def _ehlo(client: smtplib.SMTP) -> None:
        # smtplib returns a refused EHLO rather than raising: a 421 is kept as the reply it is.
        code, text = client.ehlo()
        if not 200 <= code < 300:
            raise smtplib.SMTPResponseException(code, text)

    def _authenticate(self, client: smtplib.SMTP, password: str) -> None:
        """AUTH PLAIN (RFC 4616) or LOGIN, UTF-8 credentials (smtplib's encoder is ASCII-only)."""
        if not client.has_extn("auth"):
            raise smtplib.SMTPNotSupportedError("AUTH not supported")
        mechanisms = client.esmtp_features["auth"].upper().split()
        user = self.user.encode("utf-8")
        secret = password.encode("utf-8")

        def b64(value: bytes) -> str:
            return base64.b64encode(value).decode("ascii")

        def auth(mechanism: str, initial: str) -> tuple[int, bytes]:
            # The initial response rides on the command only while the line fits 512 octets.
            if len(f"AUTH {mechanism} {initial}") <= COMMAND_LINE:
                return client.docmd("AUTH", f"{mechanism} {initial}")
            code, text = client.docmd("AUTH", mechanism)
            return client.docmd(initial) if code == 334 else (code, text)

        if "PLAIN" in mechanisms:
            code, text = auth("PLAIN", b64(b"\0" + user + b"\0" + secret))
        elif "LOGIN" in mechanisms:
            code, text = auth("LOGIN", b64(user))
            if code == 334:
                code, text = client.docmd(b64(secret))
        else:
            raise smtplib.SMTPNotSupportedError("no AUTH mechanism in common")
        # Only a 235 on this connection authenticates; anything else (a 503 included: this
        # fresh connection had no earlier AUTH) is a refusal, classed by its code.
        if code != 235:
            raise smtplib.SMTPAuthenticationError(code, text)

    def receive(self, request: InboundRequest) -> Answer:
        raise NotInteractive("email has no inbound: answers come through the console")

    def edit(self, ref: DeliveryRef, update: NotificationUpdate | Notification) -> None:
        raise DeliveryFailed("an email cannot be edited once sent", retryable=False)
