"""The Web Push channel adapter (SY-DEC-042 Build entry 8), entry point `webpush`.

An `Address` is a browser's push subscription: `value` its endpoint, `material` its `p256dh`
and `auth` (base64url, as the browser's `PushSubscription.toJSON()` gives them). `send` POSTs
one RFC 8291 `aes128gcm` message, signed with an RFC 8292 VAPID JWT, holding only
`{text: CONTENT_FREE_TEXT, workspace, actions: [{label, link}]}`: every answer is a console
link, and nothing of the item (project, id, title, state, reason, question) or any token is
ever sent. The console's service worker (console/src/notify/sw.ts) shows it.

Web Push establishes no acting identity ((1).2), so the channel has no inbound and no edit:
`receive` raises `NotInteractive`, `edit` raises `DeliveryFailed(retryable=False)`.

Every send checks its destination first ((1).3): scheme https, port 443, no userinfo, a host in
`PUSH_SERVICES`, and every address the host resolves to public. It then connects to the
checked address itself (no second resolution), with the TLS server name and Host header set to
the host, follows no redirect and reads nothing of the answer but its status and Location.

Settings: `PUSH_SERVICES` (comma-separated hosts, `*.` for any subdomain), `SUBJECT` (the VAPID
`sub`, a `mailto:` or `https:` URL) and `TTL` (seconds). Secret: `vapid_private_key`, the PEM
P-256 key. The resolver and connector are constructor arguments, the standard library's by
default: the seams the tests use. Standard library HTTP and `cryptography` only.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import struct
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from typing import ClassVar, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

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

CHANNEL = "webpush"
#: The browser vendors' documented push services (Chrome, Firefox, Safari, Edge).
DEFAULT_PUSH_SERVICES = (
    "fcm.googleapis.com,updates.push.services.mozilla.com,web.push.apple.com,*.notify.windows.com"
)
DEFAULT_TTL = 86400
#: A VAPID JWT's lifetime: RFC 8292 allows up to 24 hours; the spec keeps it within 12.
JWT_LIFETIME = 12 * 60 * 60
#: The one record's size (RFC 8188 `rs`). RFC 8291 section 4 requires `rs` to be greater than
#: the encrypted record (plaintext, delimiter, padding and tag): a payload that does not fit
#: strictly within one record is refused.
RECORD_SIZE = 4096
#: What an encrypted record adds to its plaintext: the padding delimiter and the GCM tag.
RECORD_OVERHEAD = 1 + 16
#: The largest plaintext `encrypt` takes: its record stays strictly shorter than `rs`.
MAX_PLAINTEXT = RECORD_SIZE - RECORD_OVERHEAD - 1
#: Link-local metadata addresses refused even where `is_global` would not catch them.
METADATA_ADDRESSES = frozenset(
    {ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")}
)
#: The only IPv6 addresses connected to: global unicast (RFC 4291 2000::/3), which leaves out
#: multicast, site-local, unique-local, link-local, loopback and the IPv4-embedding ranges
#: (IPv4-compatible, NAT64) outside it. Python 3.11's `is_global` admits some of these.
IPV6_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")
#: Inside 2000::/3 but carrying an IPv4 address a relay would reach: 6to4 and Teredo.
IPV6_REFUSED = (ipaddress.ip_network("2002::/16"), ipaddress.ip_network("2001::/32"))
#: A host name: dot-separated LDH labels, ASCII only (an IDN arrives as its A-label).
HOST_NAME = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*")
#: An RFC 3986 path and query: unreserved, sub-delims, ':', '@', '/', '?' and percent-encodings
#: only, so the request line http.client writes is the endpoint's, byte for byte.
REQUEST_TARGET = re.compile(r"/(?:[A-Za-z0-9\-._~!$&'()*+,;=:@/?]|%[0-9A-Fa-f]{2})*")
TIMEOUT = 10.0


class Connection(Protocol):
    """What `send` uses of an `http.client.HTTPSConnection`."""

    def request(
        self, method: str, url: str, body: bytes | None = ..., headers: Mapping[str, str] = ...
    ) -> None: ...

    def getresponse(self) -> http.client.HTTPResponse: ...

    def close(self) -> None: ...


#: `resolver(host, port)`: every address the host resolves to.
Resolver = Callable[[str, int], Sequence[str]]
#: `connector(address, host, port)`: an HTTPS connection to `address` whose TLS server name and
#: Host header are `host`.
Connector = Callable[[str, str, int], Connection]


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(text: str) -> bytes:
    text = text.strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def resolve(host: str, port: int) -> list[str]:
    """Every address `host` resolves to, by the standard library."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """An HTTPS connection to one checked address: TCP to `address`, TLS with SNI and
    certificate checks against `host`, and `host` in the Host header. Nothing is resolved."""

    def __init__(
        self,
        address: str,
        host: str,
        port: int = 443,
        *,
        context: ssl.SSLContext | None = None,
        timeout: float = TIMEOUT,
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self.address = address
        self.tls_context = context or ssl.create_default_context()

    def connect(self) -> None:
        sock = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self.tls_context.wrap_socket(sock, server_hostname=self.host)


def connect(address: str, host: str, port: int) -> PinnedHTTPSConnection:
    """The standard library's connection to a checked address."""
    return PinnedHTTPSConnection(address, host, port)


# RFC 8291: message encryption for Web Push (aes128gcm, RFC 8188).


def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(
    plaintext: bytes,
    ua_public: bytes,
    auth_secret: bytes,
    *,
    as_private: ec.EllipticCurvePrivateKey | None = None,
    salt: bytes | None = None,
) -> bytes:
    """`plaintext` as one RFC 8291 aes128gcm record for the subscription whose public key is
    `ua_public` (65-byte uncompressed P-256 point) and auth secret `auth_secret`. The sender's
    key pair and the salt are fresh unless given (the RFC's test vectors give them)."""
    if len(plaintext) > MAX_PLAINTEXT:
        raise ValueError("the payload does not fit one record")
    user = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    sender = as_private or ec.generate_private_key(ec.SECP256R1())
    as_public = sender.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    salt = os.urandom(16) if salt is None else salt
    ecdh_secret = sender.exchange(ec.ECDH(), user)
    key_info = b"WebPush: info\x00" + ua_public + as_public
    ikm = _hkdf(auth_secret, ecdh_secret, key_info, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    # The last (and only) record: the plaintext, then the delimiter 0x02, no padding.
    record = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    header = salt + struct.pack("!IB", RECORD_SIZE, len(as_public)) + as_public
    return header + record


def decrypt(body: bytes, ua_private: ec.EllipticCurvePrivateKey, auth_secret: bytes) -> bytes:
    """The plaintext of a one-record aes128gcm message: the receiving side of `encrypt`.
    Raises `ValueError` for anything else."""
    if len(body) < 21:
        raise ValueError("too short for an aes128gcm header")
    salt = body[:16]
    rs, idlen = struct.unpack("!IB", body[16:21])
    as_public = body[21 : 21 + idlen]
    record = body[21 + idlen :]
    # RFC 8291 section 4: one record, and `rs` greater than that record.
    if idlen != 65 or rs < 18 or len(record) < 17 or len(record) >= rs:
        raise ValueError("not one aes128gcm record keyed by a P-256 point")
    sender = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public)
    ua_public = ua_private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    ecdh_secret = ua_private.exchange(ec.ECDH(), sender)
    ikm = _hkdf(auth_secret, ecdh_secret, b"WebPush: info\x00" + ua_public + as_public, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    try:
        padded = AESGCM(cek).decrypt(nonce, record, None)
    except InvalidTag:
        raise ValueError("the record does not decrypt") from None
    content = padded.rstrip(b"\x00")
    if not content.endswith(b"\x02"):
        raise ValueError("the record is not the last record")
    return content[:-1]


# RFC 8292: VAPID.


def vapid_jwt(key: ec.EllipticCurvePrivateKey, audience: str, subject: str, expires: int) -> str:
    """An ES256 JWT with `aud`, `exp` and `sub` (RFC 8292 section 2)."""
    header = b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = {"aud": audience, "exp": expires, "sub": subject}
    body = b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    r, s = decode_dss_signature(key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
    return f"{header}.{body}.{b64url(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def _host_allowed(host: str, services: Sequence[str]) -> bool:
    for service in services:
        if service.startswith("*."):
            suffix = service[1:]
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == service:
            return True
    return False


def is_public(address: str) -> bool:
    """Whether a resolved address may be connected to: a global unicast address, not a
    metadata address. An allow-list: `is_global` alone admits multicast and (IPv6) site-local
    and IPv4-compatible addresses on Python 3.11, so every address must also be unicast,
    unreserved and, for IPv6, inside 2000::/3 and outside 6to4 and Teredo."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip not in IPV6_GLOBAL_UNICAST or any(ip in net for net in IPV6_REFUSED):
            return False
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_unspecified
        and not (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
        and ip not in METADATA_ADDRESSES
    )


def topic(notification_id: str) -> str:
    """The Topic of a notification's message: the same on a resend, so a push service replaces
    an undelivered copy rather than queueing two (32 URL-safe base64 characters)."""
    return b64url(hashlib.sha256(notification_id.encode()).digest())[:32]


def answer_link(link: str, answer: str) -> str:
    """The console link with `answer=<answer>` added to its query."""
    parts = urllib.parse.urlsplit(link)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query = [(k, v) for k, v in query if k != "answer"] + [("answer", answer)]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def payload(notification: Notification) -> dict[str, object]:
    """The message shown: the fixed text, the workspace and one console link per answer."""
    return {
        "text": CONTENT_FREE_TEXT,
        "workspace": notification.item.workspace if notification.item else "",
        "actions": [
            {"label": option.label, "link": answer_link(notification.link, option.answer)}
            for option in notification.answers
        ],
    }


class WebPush:
    """The Web Push channel (SY-DEC-042 Build entry 8)."""

    capabilities: ClassVar[ChannelCapabilities] = ChannelCapabilities(
        buttons=False, inbound=False, edit=False
    )

    def __init__(
        self,
        settings: Mapping[str, str],
        secret: SecretReader,
        *,
        resolver: Resolver = resolve,
        connector: Connector = connect,
        clock: Callable[[], float] = time.time,
    ) -> None:
        services = settings.get("PUSH_SERVICES", "").strip() or DEFAULT_PUSH_SERVICES
        self.services = tuple(
            s.strip().lower().rstrip(".") for s in services.split(",") if s.strip()
        )
        self.subject = settings.get("SUBJECT", "").strip()
        if not self.subject.startswith(("mailto:", "https:")):
            raise ValueError("webpush SUBJECT must be a mailto: or https: URL (the VAPID sub)")
        self.ttl = int(settings.get("TTL", "").strip() or DEFAULT_TTL)
        if self.ttl < 0:
            raise ValueError("webpush TTL must not be negative")
        key = serialization.load_pem_private_key(secret("vapid_private_key"), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
            raise ValueError("webpush vapid_private_key must be a P-256 key")
        self.key = key
        self.public_key = b64url(
            key.public_key().public_bytes(
                serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
            )
        )
        self.resolver = resolver
        self.connector = connector
        self.clock = clock

    def _material(self, address: Address) -> tuple[bytes, bytes]:
        p256dh = address.material.get("p256dh", "")
        auth = address.material.get("auth", "")
        if not p256dh or not auth:
            raise DeliveryFailed("the subscription has no p256dh and auth", retryable=False)
        try:
            ua_public = unb64url(p256dh)
            auth_secret = unb64url(auth)
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
        except ValueError:
            raise DeliveryFailed("the subscription's p256dh is not a P-256 key", False) from None
        if len(ua_public) != 65 or len(auth_secret) != 16:
            raise DeliveryFailed("the subscription's p256dh or auth is malformed", False)
        return ua_public, auth_secret

    def _destination(self, endpoint: str) -> tuple[str, str, str]:
        """The checked host, the address to connect to and the request path; a refused
        endpoint raises `DeliveryFailed(retryable=False)` before any connection."""

        def refuse(why: str) -> DeliveryFailed:
            return DeliveryFailed(f"push endpoint refused: {why}", retryable=False)

        try:
            parts = urllib.parse.urlsplit(endpoint)
            port = parts.port
        except ValueError:
            raise refuse("not a URL with a valid port") from None
        if parts.scheme != "https":
            raise refuse("not https")
        if "@" in parts.netloc:
            raise refuse("it carries userinfo")
        if port not in (None, 443):
            raise refuse("not port 443")
        host = (parts.hostname or "").rstrip(".")
        if not HOST_NAME.fullmatch(host) or not _host_allowed(host, self.services):
            raise refuse(f"host {host!r} is not in PUSH_SERVICES")
        path = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
        if not REQUEST_TARGET.fullmatch(path):
            raise refuse("its path is not a valid HTTP request target")
        try:
            addresses = list(self.resolver(host, 443))
        except OSError as error:
            raise DeliveryFailed(f"push endpoint did not resolve: {error}", True) from None
        if not addresses:
            raise refuse(f"host {host!r} resolves to nothing")
        private = [a for a in addresses if not is_public(a)]
        if private:
            raise refuse(f"host {host!r} resolves to a non-public address {private[0]}")
        return host, addresses[0], path

    def send(self, address: Address, notification: Notification) -> DeliveryRef:
        ua_public, auth_secret = self._material(address)
        try:
            message = json.dumps(payload(notification), separators=(",", ":")).encode()
        except ValueError as error:
            raise DeliveryFailed(f"the message cannot be built: {error}", False) from None
        if len(message) > MAX_PLAINTEXT:
            raise DeliveryFailed(
                f"the message ({len(message)} bytes) does not fit one record", retryable=False
            )
        host, ip, path = self._destination(address.value)
        body = encrypt(message, ua_public, auth_secret)
        jwt = vapid_jwt(self.key, f"https://{host}", self.subject, int(self.clock()) + JWT_LIFETIME)
        headers = {
            "Authorization": f"vapid t={jwt}, k={self.public_key}",
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(self.ttl),
            "Topic": topic(notification.id),
            "Urgency": "high",
        }
        try:
            connection = self.connector(ip, host, 443)
        except OSError as error:
            raise DeliveryFailed(f"push service unreachable: {error}", retryable=True) from None
        try:
            connection.request("POST", path, body=body, headers=headers)
            response = connection.getresponse()
            status = response.status
            location = response.getheader("Location") or ""
        except (ValueError, http.client.InvalidURL) as error:
            # A request http.client will not write (the target is checked before, so this is
            # a backstop): the endpoint is malformed and a retry would fail the same way.
            raise DeliveryFailed(f"push request is malformed: {error}", retryable=False) from None
        except (OSError, http.client.HTTPException) as error:
            raise DeliveryFailed(f"push service unreachable: {error}", retryable=True) from None
        finally:
            connection.close()
        if status == 201:
            return DeliveryRef(CHANNEL, location)
        if status == 429 or 500 <= status <= 599:
            raise DeliveryFailed(f"push service answered {status}", retryable=True)
        if 300 <= status <= 399:
            raise DeliveryFailed(f"push service redirected ({status}); not followed", False)
        if status in (404, 410):
            raise DeliveryFailed(f"push subscription is gone ({status})", retryable=False)
        raise DeliveryFailed(f"push service answered {status}", retryable=False)

    def receive(self, request: InboundRequest) -> Answer:
        raise NotInteractive("Web Push has no inbound: it establishes no acting identity")

    def edit(self, ref: DeliveryRef, update: NotificationUpdate | Notification) -> None:
        raise DeliveryFailed("Web Push cannot edit a delivered message", retryable=False)
