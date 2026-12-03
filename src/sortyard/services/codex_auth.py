"""The Codex (ChatGPT) device-code sign-in over HTTP: the issuer port of sortyard.api.

Three calls, as the Codex CLI makes them (legacy reference: k3s-harness control-plane/auth.py
codex_start, codex_poll and _codex_exchange):

- `POST {issuer}/api/accounts/deviceauth/usercode` {client_id} -> {device_auth_id, user_code,
  interval}; 404 means device-code login is off for the account.
- `POST {issuer}/api/accounts/deviceauth/token` {device_auth_id, user_code} -> 200
  {authorization_code, code_verifier} once approved; 403 and 404 while still pending.
- `POST {issuer}/oauth/token` {grant_type authorization_code, the code, the verifier,
  redirect_uri {issuer}/deviceauth/callback, the Codex client id} -> the tokens.

Every body is JSON, as the legacy client sent it in production. Every request names itself
(`User-Agent: sortyard/<version>`): the issuer's edge answers urllib's default User-Agent with
HTTP 530 (a Cloudflare 1xxx route error), so with it no sign-in could start.

The issuer is SORTYARD_CODEX_ISSUER (default https://auth.openai.com), so a test or a replica
points it at a fake. No redirect is followed (a redirect would carry the grant elsewhere), and
no error text carries a response body: an answer is described by its status only.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any

from sortyard import __version__
from sortyard.api.subscription_ports import CodexError, DeviceCode, DeviceCodeOff, Grant

ISSUER = "https://auth.openai.com"
#: The Codex CLI's public OAuth client id.
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
TIMEOUT_SECONDS = 15.0
#: Sent on every request: the issuer's edge refuses urllib's default (HTTP 530).
USER_AGENT = f"sortyard/{__version__}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class HttpCodexIssuer:
    def __init__(self, issuer: str = ISSUER, timeout: float = TIMEOUT_SECONDS) -> None:
        self._issuer = issuer.rstrip("/")
        self._timeout = timeout
        self.verification_url = self._issuer + "/codex/device"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] = os.environ) -> HttpCodexIssuer:
        return cls(environ.get("SORTYARD_CODEX_ISSUER") or ISSUER)

    def _post(self, path: str, body: Mapping[str, str]) -> tuple[int, Any]:
        request = urllib.request.Request(
            self._issuer + path,
            data=json.dumps(body).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with _OPENER.open(request, timeout=self._timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            # An error answer is its status: its body is not read (nothing here uses it, and a
            # body that stalls or is cut short would turn a refusal into a lost answer).
            error.close()
            return error.code, None
        except (OSError, ValueError, http.client.HTTPException) as error:
            # No answer, or one cut short: DNS, refused, timeout, a truncated body.
            raise CodexError(
                f"the issuer did not answer ({type(error).__name__})", transient=True
            ) from None
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        return status, parsed

    def user_code(self) -> DeviceCode:
        status, body = self._post("/api/accounts/deviceauth/usercode", {"client_id": CLIENT_ID})
        if status == 404:
            raise DeviceCodeOff("device-code login is not enabled for this ChatGPT account")
        _check(status, "device-code request")
        if not isinstance(body, dict):
            raise CodexError("the device-code request answered an unexpected shape")
        device_auth_id = body.get("device_auth_id")
        code = body.get("user_code") or body.get("usercode")
        if not isinstance(device_auth_id, str) or not isinstance(code, str):
            raise CodexError("the device-code request answered an unexpected shape")
        try:
            interval = int(str(body.get("interval", "5")).strip())
        except ValueError:
            interval = 5
        return DeviceCode(device_auth_id, code, max(2, min(interval, 30)))

    def poll(self, device_auth_id: str, user_code: str) -> Grant | None:
        status, body = self._post(
            "/api/accounts/deviceauth/token",
            {"device_auth_id": device_auth_id, "user_code": user_code},
        )
        if status in (403, 404):
            return None
        _check(status, "device grant")
        code = body.get("authorization_code") if isinstance(body, dict) else None
        verifier = body.get("code_verifier") if isinstance(body, dict) else None
        if not isinstance(code, str) or not isinstance(verifier, str):
            raise CodexError("the device grant answered an unexpected shape")
        return Grant(code, verifier)

    def exchange(self, grant: Grant) -> dict[str, Any]:
        status, body = self._post(
            "/oauth/token",
            {
                "grant_type": "authorization_code",
                "client_id": CLIENT_ID,
                "code": grant.authorization_code,
                "redirect_uri": self._issuer + "/deviceauth/callback",
                "code_verifier": grant.code_verifier,
            },
        )
        _check(status, "token exchange")
        # The Codex CLI needs all three (codex-rs login token_data.rs): a partial answer is
        # refused before anything is written, so it never replaces a working sign-in.
        tokens = ("id_token", "access_token", "refresh_token")
        if not isinstance(body, dict) or not all(
            isinstance(body.get(name), str) and body[name] for name in tokens
        ):
            raise CodexError("the token exchange answered without an id, access and refresh token")
        return {name: body[name] for name in tokens}


def _check(status: int, what: str) -> None:
    if status == 200:
        return
    raise CodexError(f"the {what} failed (HTTP {status})", transient=status >= 500 or status == 429)
