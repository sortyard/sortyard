"""A strict in-process SMTP server (RFC 5321 dialogue, RFC 5322 messages); see README.md.

`FakeSMTP(security=..., user=..., password=..., sender=...)` serves on 127.0.0.1 with a test
certificate made with `cryptography` (`cafile` is the file a client trusts). It speaks EHLO,
STARTTLS (security `starttls`: required before AUTH) or implicit TLS (security `tls`), AUTH
PLAIN and LOGIN (required before MAIL), MAIL, RCPT, DATA, RSET, NOOP and QUIT. A message is
refused (554) without a valid RFC 5322 Message-ID (`<left@right>`) and Date, a From equal to
`sender`, or a List-Unsubscribe that is one literal `<http(s) or mailto URL>` (RFC 2369), or with
an RFC 2047 encoded word over 75 characters or a header line over 998. A command line over 512
octets gets 500 (RFC 5321 4.5.3.1.4; an AUTH response line may run to 12288, RFC 4954 4).
A MAIL or RCPT whose path is not one `<local@domain>` mailbox gets 501, and 8-bit data without
BODY=8BITMIME is refused (RFC 6152); `eightbitmime` False stops advertising it. `ehlo_reply`,
`rcpt_reply` and `auth_reply` override those replies, `auth_mechanisms` is the AUTH line
advertised, `command_lines` every line read outside DATA; `drop_in_data` closes the connection
mid-DATA. Accepted messages are in `messages`.
"""

from __future__ import annotations

import base64
import datetime as dt
import email
import email.policy
import ipaddress
import pathlib
import re
import socketserver
import ssl
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

REQUIRED_HEADERS = ("Message-ID", "Date", "From", "List-Unsubscribe")
# RFC 5321 4.1.1.2-3: "MAIL FROM:<path> [params]" and "RCPT TO:<path> [params]".
# The path is one <Mailbox> (4.1.2): Local-part (Dot-string or Quoted-string, ASCII: no SMTPUTF8
# is offered) "@" Domain (dotted labels or an address literal); anything else is a 501.
ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
LOCAL_PART = rf'(?:{ATOM}(?:\.{ATOM})*|"(?:[\x20\x21\x23-\x5b\x5d-\x7e]|\\[\x20-\x7e])*")'
LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
DOMAIN = rf"(?:{LABEL}(?:\.{LABEL})*|\[[\x21-\x5a\x5e-\x7e]+\])"
MAILBOX = re.compile(rf"(?P<local>{LOCAL_PART})@(?P<domain>{DOMAIN})")
PARAMS = r"((?: [A-Za-z0-9-]+(?:=\S+)?)*)"
# The path's boundary follows the quoted-string grammar: a quoted local part may hold spaces and
# angle brackets ("first last"@example.org); outside quotes no space or bracket is allowed.
PATH = r'<((?:"(?:[^"\\\r\n]|\\.)*"|[^<>\s"])*)>'
MAIL_SYNTAX = re.compile(r"FROM:" + PATH + PARAMS, re.IGNORECASE)
RCPT_SYNTAX = re.compile(r"TO:" + PATH + PARAMS, re.IGNORECASE)
LIST_UNSUBSCRIBE = re.compile(rb"^List-Unsubscribe: <([^<>\s]+)>\r?$", re.IGNORECASE | re.MULTILINE)
# RFC 5322 3.6.4 msg-id: "<" id-left "@" id-right ">" (dot-atom-text, or a no-fold-literal right).
DOT_ATOM = rf"{ATOM}(?:\.{ATOM})*"
MESSAGE_ID = re.compile(rf"<{DOT_ATOM}@(?:{DOT_ATOM}|\[[\x21-\x5a\x5e-\x7e]*\])>")
# RFC 5322 3.3 date-time (with the obsolete UT/GMT zones of 4.3).
DATE = re.compile(
    r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), )?(?P<day>\d{1,2}) "
    r"(?P<month>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (?P<year>\d{4}) "
    r"(?P<h>\d{2}):(?P<m>\d{2})(?::(?P<s>\d{2}))? (?:[+-]\d{2}(?P<zm>\d{2})|UT|GMT)"
)
ENCODED_WORD = re.compile(rb"=\?[^?\s]+\?[BbQq]\?[^?\s]*\?=")
COMMAND_LINE = 512
AUTH_LINE = 12288


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


# RFC 3986 2: a URI is unreserved and reserved characters and %HH escapes, nothing else.
URI_CHARACTERS = re.compile(r"(?:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=]|%[0-9A-Fa-f]{2})+")


def _is_list_url(url: str) -> bool:
    """An RFC 2369 list URL this contract accepts: RFC 3986 characters and escapes only, and
    http(s) with an authority that parses (a host, and a numeric port if one is given), or
    mailto an address."""
    if not URI_CHARACTERS.fullmatch(url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme in ("http", "https"):
            parts.port  # noqa: B018 - raises ValueError for a port that does not parse
            return bool(parts.hostname)
    except ValueError:
        return False
    return parts.scheme == "mailto" and is_mailbox(urllib.parse.unquote(parts.path))


def _is_calendar_date(year: int, month: int, day: int) -> bool:
    try:
        dt.date(year, month, day)
    except ValueError:
        return False
    return True


def _weekday_matches(date: re.Match[str]) -> bool:
    """A date-time's day-of-week, when given, is the day its date falls on (RFC 5322 3.3)."""
    name = date.string[: date.string.find(",")] if "," in date.string else ""
    if not name:
        return True
    day = dt.date(int(date["year"]), MONTHS.index(date["month"]) + 1, int(date["day"]))
    return WEEKDAYS[day.weekday()] == name


def is_mailbox(path: str) -> bool:
    """`path` is one RFC 5321 Mailbox (local-part at most 64 octets, domain at most 255)."""
    match = MAILBOX.fullmatch(path)
    return (
        match is not None and len(match.group("local")) <= 64 and len(match.group("domain")) <= 255
    )


@dataclass
class Received:
    mail_from: str
    rcpt_to: list[str]
    data: bytes
    message: EmailMessage
    tls: bool
    authenticated_as: str


def make_certificate(directory: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class _Handler(socketserver.StreamRequestHandler):
    server: _Server

    def _reply(self, line: str) -> None:
        self.wfile.write(line.encode() + b"\r\n")
        self.wfile.flush()

    def _wrap(self) -> None:
        self.connection = self.request = self.server.fake.server_context.wrap_socket(
            self.request, server_side=True
        )
        self.rfile = self.connection.makefile("rb")
        self.wfile = self.connection.makefile("wb")
        self.tls = True

    def _readline(self, limit: int = COMMAND_LINE) -> str | None:
        raw = self.rfile.readline(1 << 16)
        if not raw:
            return None
        self.too_long = len(raw) > limit
        self.server.fake.command_lines.append(raw)
        return raw.decode("utf-8", "replace").rstrip("\r\n")

    def handle(self) -> None:
        fake = self.server.fake
        self.tls = False
        self.too_long = False
        if fake.security == "tls":
            try:
                self._wrap()
            except (ssl.SSLError, OSError):
                return
        self._reply("220 localhost fake ESMTP")
        greeted = False
        authed = ""
        mail_from: str | None = None
        body_8bit = False
        rcpts: list[str] = []
        while True:
            line = self._readline()
            if line is None:
                return
            if self.too_long:
                self._reply("500 5.5.2 line too long")
                continue
            verb, _, arg = line.partition(" ")
            verb = verb.upper()
            if verb in ("EHLO", "HELO"):
                if fake.ehlo_reply:
                    self._reply(fake.ehlo_reply)
                    continue
                greeted = True
                mail_from, rcpts = None, []
                extensions = ["250-localhost", "250-SIZE 10485760"]
                if fake.eightbitmime:
                    extensions.append("250-8BITMIME")
                if fake.security == "starttls" and not self.tls:
                    extensions.append("250-STARTTLS")
                if self.tls:
                    extensions.append(f"250-AUTH {fake.auth_mechanisms}")
                extensions[-1] = "250 " + extensions[-1][4:]
                for extension in extensions:
                    self._reply(extension)
            elif verb == "STARTTLS":
                if fake.security != "starttls" or self.tls:
                    self._reply("503 STARTTLS not available")
                    continue
                self._reply("220 ready to start TLS")
                try:
                    self._wrap()
                except (ssl.SSLError, OSError):
                    return
                greeted = False
            elif verb == "AUTH":
                if not greeted or not self.tls:
                    self._reply("538 encryption required")
                    continue
                user, password = self._auth(arg)
                if self.too_long:
                    self._reply("500 5.5.6 authentication exchange line too long")
                elif fake.auth_reply:
                    self._reply(fake.auth_reply)
                elif (user, password) == (fake.user, fake.password):
                    authed = user
                    self._reply("235 authenticated")
                else:
                    self._reply("535 5.7.8 authentication credentials invalid")
            elif verb == "MAIL":
                if not authed:
                    self._reply("530 authentication required")
                    continue
                mail = MAIL_SYNTAX.fullmatch(arg)
                if mail is None or not is_mailbox(mail.group(1)):
                    self._reply("501 5.5.4 syntax: MAIL FROM:<address>")
                    continue
                params = mail.group(2).upper().split()
                body_8bit = "BODY=8BITMIME" in params
                if body_8bit and not fake.eightbitmime:
                    self._reply("555 5.5.4 BODY=8BITMIME not supported")
                    continue
                mail_from, rcpts = mail.group(1), []
                self._reply("250 ok")
            elif verb == "RCPT":
                if mail_from is None:
                    self._reply("503 need MAIL")
                    continue
                # Syntax first: a malformed RCPT is a 501 whatever reply a test set for RCPT.
                rcpt = RCPT_SYNTAX.fullmatch(arg)
                if rcpt is None or not is_mailbox(rcpt.group(1)):
                    self._reply("501 5.5.4 syntax: RCPT TO:<address>")
                    continue
                if fake.rcpt_reply:
                    self._reply(fake.rcpt_reply)
                    continue
                rcpts.append(rcpt.group(1))
                self._reply("250 ok")
            elif verb == "DATA":
                if mail_from is None or not rcpts:
                    self._reply("503 need RCPT")
                    continue
                self._reply("354 end with .")
                data = self._data()
                if data is None:
                    return
                if fake.drop_in_data:
                    return
                problem = fake.check(data)
                if not problem and not body_8bit and any(byte > 0x7F for byte in data):
                    problem = "8-bit data without BODY=8BITMIME (RFC 6152)"
                if problem:
                    self._reply(f"554 {problem}")
                else:
                    try:
                        message = email.message_from_bytes(data, policy=email.policy.default)
                    except Exception as error:  # refused, never raised out of DATA
                        self._reply(f"554 message does not parse ({type(error).__name__})")
                        mail_from, rcpts = None, []
                        continue
                    fake.messages.append(
                        Received(mail_from, rcpts, data, message, self.tls, authed)
                    )
                    self._reply("250 queued")
                mail_from, rcpts = None, []
            elif verb == "RSET":
                mail_from, rcpts = None, []
                self._reply("250 ok")
            elif verb == "NOOP":
                self._reply("250 ok")
            elif verb == "QUIT":
                self._reply("221 bye")
                return
            else:
                self._reply("500 unrecognised command")

    def _data(self) -> bytes | None:
        lines: list[bytes] = []
        fake = self.server.fake
        while True:
            raw = self.rfile.readline(1 << 20)
            if not raw:
                return None
            if fake.drop_in_data and len(lines) >= 1:
                return None
            if raw in (b".\r\n", b".\n"):
                return b"".join(lines)
            if raw.startswith(b".."):
                raw = raw[1:]
            lines.append(raw)

    def _auth(self, arg: str) -> tuple[str, str]:
        mechanism, _, initial = arg.partition(" ")
        mechanism = mechanism.upper()
        try:
            if mechanism == "PLAIN":
                if not initial:
                    self._reply("334 ")
                    initial = self._readline(AUTH_LINE) or ""
                _, user, password = base64.b64decode(initial).decode().split("\0")
                return user, password
            if mechanism == "LOGIN":
                if initial:
                    user = base64.b64decode(initial).decode()
                else:
                    self._reply("334 " + base64.b64encode(b"Username:").decode())
                    user = base64.b64decode(self._readline(AUTH_LINE) or "").decode()
                self._reply("334 " + base64.b64encode(b"Password:").decode())
                password = base64.b64decode(self._readline(AUTH_LINE) or "").decode()
                return user, password
        except (ValueError, UnicodeDecodeError):
            pass
        return "", ""


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    fake: FakeSMTP


class FakeSMTP:
    def __init__(
        self,
        *,
        security: str = "starttls",
        user: str = "sortyard",
        password: str = "s3cret-pw",
        sender: str = "Sortyard <notify@example.org>",
    ) -> None:
        if security not in ("starttls", "tls"):
            raise ValueError(security)
        self.security = security
        self.user = user
        self.password = password
        self.sender = sender
        self.rcpt_reply = ""
        self.auth_reply = ""
        self.ehlo_reply = ""
        self.eightbitmime = True
        self.drop_in_data = False
        self.auth_mechanisms = "PLAIN LOGIN"
        self.command_lines: list[bytes] = []
        self.messages: list[Received] = []
        self._dir = tempfile.TemporaryDirectory()
        cert, key = make_certificate(pathlib.Path(self._dir.name))
        self.cafile = str(cert)
        self.server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        self.server_context.load_cert_chain(cert, key)
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.fake = self
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def check(self, data: bytes) -> str:
        """Why the message is refused, or "" (RFC 5322 headers this contract requires). Never
        raises: a message the checks cannot parse is refused, not an error out of DATA."""
        try:
            return self._check(data)
        except Exception as error:  # any parse failure is a refusal
            return f"message does not parse ({type(error).__name__})"

    def _check(self, data: bytes) -> str:
        message = email.message_from_bytes(data, policy=email.policy.default)
        raw = email.message_from_bytes(data, policy=email.policy.compat32)
        for header in REQUIRED_HEADERS:
            if not message.get(header):
                return f"message lacks {header}"
            # RFC 5322 3.6: Message-ID, Date and From at most once; one List-Unsubscribe field
            # here, so a second, malformed copy cannot hide behind a valid first one.
            if len(raw.get_all(header, [])) != 1:
                return f"message has more than one {header} (RFC 5322 3.6)"
        head = data.split(b"\r\n\r\n", 1)[0]
        if any(len(line) > 998 for line in head.split(b"\r\n")):
            return "a header line is over 998 characters (RFC 5322 2.1.1)"
        if any(len(word) > 75 for word in ENCODED_WORD.findall(head)):
            return "an encoded word is over 75 characters (RFC 2047 2)"

        def value(name: str) -> str:
            # RFC 5322 2.2.3 unfolding removes only a CRLF followed by WSP, and the whitespace
            # around a field body is WSP (space, tab): no other control character is stripped.
            return re.sub(r"\r?\n(?=[ \t])", "", str(raw[name])).strip(" \t")

        if not MESSAGE_ID.fullmatch(value("Message-ID")):
            return "Message-ID is not one <left@right> msg-id (RFC 5322 3.6.4)"
        date = DATE.fullmatch(value("Date"))
        if not date or not (
            int(date["year"]) >= 1900  # RFC 5322 3.3: a year of 1900 or later
            and _is_calendar_date(
                int(date["year"]), MONTHS.index(date["month"]) + 1, int(date["day"])
            )
            and int(date["h"]) <= 23
            and int(date["m"]) <= 59
            and int(date["s"] or 0) <= 60
            and int(date["zm"] or 0) <= 59  # RFC 5322 3.3: zone minutes 00-59
            and _weekday_matches(date)
        ):
            return "Date is not an RFC 5322 date-time (3.3)"
        if str(message["From"]) != self.sender:
            return "From is not the configured sender"
        unsubscribe = LIST_UNSUBSCRIBE.search(head)
        # The literal line must be the whole field: a continuation line after it (more text
        # folded in after the ">") makes the value something other than one <URL>.
        if (
            not unsubscribe
            or value("List-Unsubscribe")
            != "<" + unsubscribe.group(1).decode("ascii", "replace") + ">"
            or not _is_list_url(unsubscribe.group(1).decode("ascii", "replace"))
        ):
            return "List-Unsubscribe is not one literal <URL> (RFC 2369)"
        return ""

    def __enter__(self) -> FakeSMTP:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._dir.cleanup()
