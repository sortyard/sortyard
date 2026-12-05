"""A local OIDC issuer for the auth adapter tests, served over real HTTP on loopback.

It answers the discovery document, its JWKS, and the token endpoint of the authorization-code
flow, and it enforces what a real issuer does: a code is single-use and bound to the client,
redirect URI, nonce and PKCE challenge of the authorization request that minted it; the token
endpoint refuses a `code_verifier` whose S256 digest is not that challenge. `authorize` stands
for the user's browser at the authorization endpoint: it reads the request URL `begin` built
and mints a code carrying the claims the test wants in the ID token.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, parse_qsl, unquote_plus, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

CLIENT_ID = "sortyard-test-client"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwk(key: rsa.RSAPrivateKey, kid: str) -> dict[str, str]:
    numbers = key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": kid,
        "n": b64(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
        "e": b64(numbers.e.to_bytes(3, "big")),
    }


def sign(
    claims: Mapping[str, Any],
    key: rsa.RSAPrivateKey = KEY,
    kid: str = "k1",
    alg: str = "RS256",
) -> str:
    header = b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode())
    body = b64(json.dumps(dict(claims)).encode())
    signing_input = f"{header}.{body}".encode()
    if alg == "none":
        return f"{header}.{body}."
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{body}.{b64(signature)}"


@dataclass
class Issuer:
    url: str = ""
    keys: list[dict[str, Any]] = field(default_factory=lambda: [jwk(KEY, "k1")])
    codes: dict[str, dict[str, Any]] = field(default_factory=dict)
    token_requests: list[dict[str, str]] = field(default_factory=list)
    # What the next ID token is signed with, and claims that override the standard ones.
    signing_key: rsa.RSAPrivateKey = KEY
    signing_kid: str = "k1"
    discovery_issuer: str | None = None
    # A confidential client: the secret the token endpoint requires, and the client
    # authentication methods discovery advertises (None: not advertised, the OIDC default
    # `client_secret_basic`).
    client_secret: str | None = None
    auth_methods: list[str] | None = None
    # Where the JWKS has moved to, when set: discovery names it and it serves `keys`, while
    # the old /jwks keeps serving the keys it had (`old_keys`).
    jwks_moved_to: str | None = None
    old_keys: list[dict[str, str]] = field(default_factory=lambda: [jwk(KEY, "k1")])
    # Where /jwks redirects instead of answering, when set.
    jwks_redirect: str | None = None
    # Where /token redirects (with this status) instead of answering, when set.
    token_redirect: str | None = None
    token_redirect_status: int = 302
    # What /token answers instead, when set: its status and JSON body (an error response).
    token_answer: tuple[int, dict[str, Any]] | None = None
    # What /token writes instead, when set: raw bytes, status line and all, then it closes.
    token_raw: bytes | None = None
    # Every request served: method, path and Authorization header.
    hits: list[tuple[str, str, str | None]] = field(default_factory=list)

    def authorize(self, request_url: str, claims: Mapping[str, Any]) -> str:
        """The user signs in at the authorization endpoint: answer the code for the callback."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(request_url).query).items()}
        assert query["response_type"] == "code"
        assert query["code_challenge_method"] == "S256"
        code = secrets.token_urlsafe(16)
        self.codes[code] = {"request": query, "claims": dict(claims)}
        return code

    def id_token(self, request: Mapping[str, str], extra: Mapping[str, Any]) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.url,
            "aud": request["client_id"],
            "sub": "user-1",
            "iat": now,
            "exp": now + 300,
            "nonce": request["nonce"],
        }
        claims.update(extra)
        claims = {k: v for k, v in claims.items() if v is not None}
        return sign(claims, self.signing_key, self.signing_kid)

    def client_authenticated(self, form: Mapping[str, str], authorization: str | None) -> bool:
        if self.client_secret is None:
            return True
        methods = self.auth_methods or ["client_secret_basic"]
        if authorization and authorization.startswith("Basic "):
            pair = base64.b64decode(authorization[6:]).decode()
            client, _, secret = pair.partition(":")
            return (
                "client_secret_basic" in methods
                and "client_secret" not in form
                and unquote_plus(client) == form.get("client_id")
                and unquote_plus(secret) == self.client_secret
            )
        return "client_secret_post" in methods and form.get("client_secret") == self.client_secret

    def handle_token(
        self, form: Mapping[str, str], authorization: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        self.token_requests.append({**form, "authorization": authorization or ""})
        if not self.client_authenticated(form, authorization):
            return 401, {"error": "invalid_client"}
        held = self.codes.pop(form.get("code", ""), None)
        if held is None or form.get("grant_type") != "authorization_code":
            return 400, {"error": "invalid_grant"}
        request = held["request"]
        if (
            form.get("client_id") != request["client_id"]
            or form.get("redirect_uri") != request["redirect_uri"]
        ):
            return 400, {"error": "invalid_grant"}
        verifier = form.get("code_verifier", "")
        if b64(hashlib.sha256(verifier.encode()).digest()) != request["code_challenge"]:
            return 400, {"error": "invalid_grant"}
        return 200, {
            "access_token": "opaque",
            "token_type": "Bearer",
            "id_token": self.id_token(request, held["claims"]),
        }


@contextmanager
def serve() -> Iterator[Issuer]:
    issuer = Issuer()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def reply(self, status: int, body: Any) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            issuer.hits.append(("GET", path, self.headers.get("Authorization")))
            if path == "/.well-known/openid-configuration":
                self.reply(
                    200,
                    {
                        "issuer": issuer.discovery_issuer or issuer.url,
                        "authorization_endpoint": f"{issuer.url}/authorize",
                        "token_endpoint": f"{issuer.url}/token",
                        "jwks_uri": f"{issuer.url}{issuer.jwks_moved_to or '/jwks'}",
                        "response_types_supported": ["code"],
                        "code_challenge_methods_supported": ["S256"],
                        "id_token_signing_alg_values_supported": ["RS256"],
                        **(
                            {"token_endpoint_auth_methods_supported": issuer.auth_methods}
                            if issuer.auth_methods is not None
                            else {}
                        ),
                    },
                )
            elif issuer.jwks_moved_to and path == issuer.jwks_moved_to:
                self.reply(200, {"keys": issuer.keys})
            elif path == "/jwks" and issuer.jwks_moved_to:
                self.reply(200, {"keys": issuer.old_keys})
            elif path == "/jwks" and issuer.jwks_redirect:
                self.send_response(302)
                self.send_header("Location", issuer.jwks_redirect)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path == "/jwks":
                self.reply(200, {"keys": issuer.keys})
            else:
                self.reply(404, {"error": "not_found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            form = dict(parse_qsl(self.rfile.read(length).decode()))
            issuer.hits.append(
                ("POST", urlsplit(self.path).path, self.headers.get("Authorization"))
            )
            if urlsplit(self.path).path != "/token":
                self.reply(404, {"error": "not_found"})
                return
            if issuer.token_redirect:
                self.send_response(issuer.token_redirect_status)
                self.send_header("Location", issuer.token_redirect)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if issuer.token_raw is not None:
                self.wfile.write(issuer.token_raw)
                self.wfile.flush()
                self.close_connection = True
                return
            if issuer.token_answer is not None:
                issuer.handle_token(form, self.headers.get("Authorization"))
                self.reply(*issuer.token_answer)
                return
            self.reply(*issuer.handle_token(form, self.headers.get("Authorization")))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    issuer.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield issuer
    finally:
        server.shutdown()
        server.server_close()
