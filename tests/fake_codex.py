"""A strict fake of the Codex (ChatGPT) issuer's device-code sign-in, served over real HTTP.

The three endpoints the Codex CLI's device-code login calls, as the legacy client called them in
production (k3s-harness control-plane/auth.py codex_start, codex_poll, _codex_exchange):

- `POST /api/accounts/deviceauth/usercode` {client_id} -> 200 {device_auth_id, user_code,
  interval}; 404 when device-code login is off for the account (`device_code_off`).
- `POST /api/accounts/deviceauth/token` {device_auth_id, user_code} -> 403 while the person
  has not approved the code (`approve` approves it), 200 {authorization_code, code_verifier}
  once approved, 404 for a grant it never issued.
- `POST /oauth/token` {grant_type: authorization_code, client_id, code, redirect_uri,
  code_verifier} -> 200 {id_token, access_token, refresh_token}; an authorization code is
  single-use, as the issuer's is (a second exchange is 400).

A request without a User-Agent, or with urllib's default one (`Python-urllib/...`), is answered
530 with a `cf_route_error` body, as the real issuer's edge answers it (observed 2026-12-03 from
pegasus and from another host: the same request with any other User-Agent is answered 200), and
kept in `violations`. A request with another content type, a body field it does not know or a
missing one, or the wrong client id or redirect URI is a violation, kept in `violations` and
answered 400. The
tokens are JWT-shaped (unsigned): the id token carries an e-mail and the ChatGPT account id,
the access token its expiry. `outage` makes every endpoint answer 503, `exchange_outage` only
the token exchange (before it uses the code); `partial` makes the exchange answer without a
refresh token; `truncate` cuts every answer short (fewer bytes than its Content-Length).
"""

from __future__ import annotations

import base64
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from sortyard.services.codex_auth import CLIENT_ID

EMAIL = "owner@example.test"
ACCOUNT = "acct-1234"
ACCESS_LIFETIME = 10 * 86400


def jwt(claims: dict[str, Any]) -> str:
    def part(doc: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(doc).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


@dataclass
class FakeCodex:
    device_code_off: bool = False
    outage: bool = False
    exchange_outage: bool = False
    partial: bool = False
    truncate: bool = False
    violations: list[str] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    # The User-Agent of each call, in the order of `calls`.
    agents: list[str | None] = field(default_factory=list)
    # device_auth_id -> {user_code, approved, code, verifier}
    grants: dict[str, dict[str, Any]] = field(default_factory=dict)
    # authorization code -> verifier, while unused
    codes: dict[str, str] = field(default_factory=dict)
    issued: list[dict[str, str]] = field(default_factory=list)
    url: str = ""

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self) -> FakeCodex:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                status, body = fake.handle(
                    self.path, self.headers.get("Content-Type"), raw, self.headers.get("User-Agent")
                )
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload) + (50 if fake.truncate else 0)))
                self.end_headers()
                self.wfile.write(payload)
                if fake.truncate:
                    self.close_connection = True

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        # Polled often: `shutdown` waits for the next poll, 0.5 s by default, on every exit.
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=10)

    def approve(self, user_code: str) -> None:
        """The person entered `user_code` at the verification URL and approved it."""
        with self._lock:
            (grant,) = [g for g in self.grants.values() if g["user_code"] == user_code]
            grant["approved"] = True

    def _refuse(self, what: str) -> tuple[int, dict[str, Any]]:
        self.violations.append(what)
        return 400, {"error": "invalid_request"}

    def handle(
        self, path: str, content_type: str | None, raw: bytes, user_agent: str | None = None
    ) -> tuple[int, Any]:
        with self._lock:
            self.calls.append(path)
            self.agents.append(user_agent)
            if not user_agent or user_agent.startswith("Python-urllib"):
                self.violations.append(f"{path}: user agent {user_agent!r}")
                return 530, {"error": {"code": 530, "type": "cf_route_error"}}
            if self.outage:
                return 503, {"error": "unavailable"}
            if (content_type or "").split(";")[0].strip() != "application/json":
                return self._refuse(f"{path}: content type {content_type!r}")
            try:
                body = json.loads(raw)
            except ValueError:
                return self._refuse(f"{path}: the body is not JSON")
            if not isinstance(body, dict):
                return self._refuse(f"{path}: the body is not an object")
            if path == "/api/accounts/deviceauth/usercode":
                return self._usercode(body)
            if path == "/api/accounts/deviceauth/token":
                return self._token(body)
            if path == "/oauth/token":
                return self._exchange(body)
            return 404, {"error": "not_found"}

    def _usercode(self, body: dict[str, Any]) -> tuple[int, Any]:
        if body != {"client_id": CLIENT_ID}:
            return self._refuse(f"usercode: body {sorted(body)} or client id")
        if self.device_code_off:
            return 404, {"error": "device_code_login_disabled"}
        device_auth_id = "dev-" + secrets.token_hex(6)
        user_code = secrets.token_hex(2).upper() + "-" + secrets.token_hex(2).upper()
        self.grants[device_auth_id] = {"user_code": user_code, "approved": False}
        return 200, {"device_auth_id": device_auth_id, "user_code": user_code, "interval": "5"}

    def _token(self, body: dict[str, Any]) -> tuple[int, Any]:
        if set(body) != {"device_auth_id", "user_code"}:
            return self._refuse(f"deviceauth/token: body {sorted(body)}")
        grant = self.grants.get(body["device_auth_id"])
        if grant is None or grant["user_code"] != body["user_code"]:
            return 404, {"error": "unknown_device_auth"}
        if not grant["approved"]:
            return 403, {"error": "authorization_pending"}
        if "code" not in grant:
            grant["code"], grant["verifier"] = secrets.token_hex(8), secrets.token_hex(16)
            self.codes[grant["code"]] = grant["verifier"]
        return 200, {"authorization_code": grant["code"], "code_verifier": grant["verifier"]}

    def _exchange(self, body: dict[str, Any]) -> tuple[int, Any]:
        if self.exchange_outage:
            return 503, {"error": "unavailable"}
        wanted = {"grant_type", "client_id", "code", "redirect_uri", "code_verifier"}
        if set(body) != wanted:
            return self._refuse(f"oauth/token: body {sorted(body)}")
        if body["grant_type"] != "authorization_code" or body["client_id"] != CLIENT_ID:
            return self._refuse("oauth/token: grant type or client id")
        if body["redirect_uri"] != self.url + "/deviceauth/callback":
            return self._refuse(f"oauth/token: redirect_uri {body['redirect_uri']!r}")
        if self.codes.get(body["code"]) != body["code_verifier"]:
            return 400, {"error": "invalid_grant"}
        del self.codes[body["code"]]
        now = int(time.time())
        tokens = {
            "id_token": jwt(
                {
                    "email": EMAIL,
                    "https://api.openai.com/auth": {"chatgpt_account_id": ACCOUNT},
                    "exp": now + 3600,
                }
            ),
            "access_token": jwt({"exp": now + ACCESS_LIFETIME, "sub": "user"}),
            "refresh_token": "rt-" + secrets.token_hex(12),
        }
        if self.partial:
            del tokens["refresh_token"]
        self.issued.append(tokens)
        return 200, tokens
