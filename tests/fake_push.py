"""The strict fake push service (SY-DEC-042 Build entry 8), held to tests/contracts/webpush/.

A TLS HTTP server on 127.0.0.1, with a certificate generated for its push-service host, that
takes a Web Push message as a browser vendor's push service does and refuses anything else:

- `401` for a missing or malformed `Authorization: vapid t=<jwt>, k=<key>` (RFC 8292): a `k`
  other than the application server key the subscription was made with, a JWT whose ES256
  signature does not verify with `k`, whose header is not `{"typ": "JWT", "alg": "ES256"}`,
  whose `aud` is not this service's origin, whose `exp` is past or more than 24 hours ahead, or
  whose `sub` is not a `mailto:` or `https:` URL;
- `400` for a body that is not `Content-Encoding: aes128gcm`, has no integer `TTL`, a `Topic`
  that is not up to 32 URL-safe base64 characters, or does not decrypt (RFC 8291, one record)
  with the subscription's private key and auth secret; `404` for a path that is no
  subscription;
- otherwise the answer the test set (`answer`, default `201` with a fresh Location): `404`,
  `410`, `429`, `500` or a redirect with its Location, on demand.

Every request is recorded in `received`, with its decrypted payload when it decrypted.
"""

from __future__ import annotations

import datetime as dt
import http.server
import json
import re
import ssl
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.x509.oid import NameOID

from sortyard.notify.adapters.webpush import b64url, decrypt, unb64url

MAX_EXP_AHEAD = 24 * 60 * 60
TOPIC = re.compile(r"[A-Za-z0-9_-]{1,32}")


class VapidRefused(Exception):
    """A VAPID Authorization the push service refuses (401)."""


def verify_vapid(
    authorization: str, *, server_key: bytes, audience: str, now: float
) -> dict[str, Any]:
    """The claims of a `vapid t=..., k=...` Authorization that holds RFC 8292 for a push
    service whose origin is `audience` and a subscription made with `server_key` (the
    uncompressed P-256 point); else `VapidRefused`."""
    scheme, _, rest = authorization.partition(" ")
    if scheme.lower() != "vapid":
        raise VapidRefused("not a vapid Authorization")
    params: dict[str, str] = {}
    for part in rest.split(","):
        name, sep, value = part.strip().partition("=")
        if not sep:
            raise VapidRefused("malformed vapid parameters")
        params[name.strip().lower()] = value.strip()
    if set(params) != {"t", "k"}:
        raise VapidRefused("vapid needs t and k")
    try:
        key_bytes = unb64url(params["k"])
    except ValueError:
        raise VapidRefused("k is not base64url") from None
    if key_bytes != server_key:
        raise VapidRefused("k is not the subscription's application server key")
    pieces = params["t"].split(".")
    if len(pieces) != 3:
        raise VapidRefused("t is not a JWS compact serialization")
    try:
        header = json.loads(unb64url(pieces[0]))
        claims = json.loads(unb64url(pieces[1]))
        signature = unb64url(pieces[2])
        key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key_bytes)
    except ValueError:
        raise VapidRefused("t does not decode") from None
    if header != {"typ": "JWT", "alg": "ES256"} and header != {"alg": "ES256", "typ": "JWT"}:
        raise VapidRefused(f"JWT header {header!r} is not ES256")
    if len(signature) != 64:
        raise VapidRefused("ES256 signature is not 64 bytes")
    try:
        key.verify(
            encode_dss_signature(
                int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
            ),
            f"{pieces[0]}.{pieces[1]}".encode("ascii"),
            ec.ECDSA(hashes.SHA256()),
        )
    except InvalidSignature:
        raise VapidRefused("JWT signature does not verify with k") from None
    if not isinstance(claims, dict) or claims.get("aud") != audience:
        raise VapidRefused(f"aud is not {audience}")
    exp = claims.get("exp")
    if not isinstance(exp, int) or isinstance(exp, bool) or exp <= now:
        raise VapidRefused("exp is missing or past")
    if exp > now + MAX_EXP_AHEAD:
        raise VapidRefused("exp is more than 24 hours ahead")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.startswith(("mailto:", "https:")):
        raise VapidRefused("sub is not a mailto: or https: URL")
    return claims


@dataclass(frozen=True)
class Subscription:
    """A browser's push subscription to the fake: what `PushSubscription.toJSON()` gives the
    application server, and the private key and auth secret only the browser holds."""

    endpoint: str
    p256dh: str
    auth: str
    private_key: ec.EllipticCurvePrivateKey
    auth_secret: bytes

    @property
    def material(self) -> dict[str, str]:
        return {"p256dh": self.p256dh, "auth": self.auth}


@dataclass
class Received:
    path: str
    headers: Mapping[str, str]
    status: int
    payload: bytes | None = None
    refused: str = ""


@dataclass
class Answer:
    status: int
    location: str = ""


def _certificate(host: str, directory: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@dataclass
class FakePushService:
    """The fake, serving `host` (its certificate's name and its JWT audience's origin) on
    127.0.0.1:`port` once started. `server_key` is the application server's public key the
    subscriptions are made with."""

    server_key: bytes
    host: str = "fcm.googleapis.com"
    clock: Callable[[], float] = time.time
    answer: Answer = field(default_factory=lambda: Answer(201))
    received: list[Received] = field(default_factory=list)
    subscriptions: dict[str, Subscription] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.cert, key = _certificate(self.host, Path(self._dir.name))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, key)
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                fake._handle(self)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._dir.cleanup()

    @property
    def origin(self) -> str:
        return f"https://{self.host}"

    def client_context(self) -> ssl.SSLContext:
        """A client TLS context that trusts this fake's certificate (and nothing else)."""
        return ssl.create_default_context(cafile=str(self.cert))

    def subscribe(self) -> Subscription:
        key = ec.generate_private_key(ec.SECP256R1())
        auth = uuid.uuid4().bytes
        public = key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        path = f"/fcm/send/{uuid.uuid4().hex}"
        subscription = Subscription(f"{self.origin}{path}", b64url(public), b64url(auth), key, auth)
        self.subscriptions[path] = subscription
        return subscription

    def _handle(self, request: http.server.BaseHTTPRequestHandler) -> None:
        headers = {k: v for k, v in request.headers.items()}
        length = int(request.headers.get("Content-Length") or 0)
        body = request.rfile.read(length)
        record = Received(request.path, headers, 0)
        self.received.append(record)

        def reply(status: int, location: str = "", why: str = "") -> None:
            record.status, record.refused = status, why
            request.send_response(status)
            if location:
                request.send_header("Location", location)
            request.send_header("Content-Length", "0")
            request.end_headers()

        try:
            verify_vapid(
                request.headers.get("Authorization", ""),
                server_key=self.server_key,
                audience=self.origin,
                now=self.clock(),
            )
        except VapidRefused as refused:
            return reply(401, why=str(refused))
        subscription = self.subscriptions.get(request.path)
        if subscription is None:
            return reply(404, why="no such subscription")
        if request.headers.get("Content-Encoding") != "aes128gcm":
            return reply(400, why="Content-Encoding is not aes128gcm")
        if not (request.headers.get("TTL") or "").isdigit():
            return reply(400, why="no integer TTL")
        topic = request.headers.get("Topic")
        if topic is not None and not TOPIC.fullmatch(topic):
            return reply(400, why="Topic is not up to 32 URL-safe base64 characters")
        try:
            record.payload = decrypt(body, subscription.private_key, subscription.auth_secret)
        except ValueError as error:
            return reply(400, why=f"body does not decrypt: {error}")
        answer = self.answer
        if answer.status == 201:
            return reply(201, answer.location or f"{self.origin}/m/{uuid.uuid4().hex}")
        return reply(answer.status, answer.location)
