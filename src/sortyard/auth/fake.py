"""A strict fake adapter, for tests (SY-DEC-028 build entry 1).

It answers only what it can verify: a token it signed itself (HMAC-SHA256 under its own key),
unexpired, naming an issuer and subject, and carrying a second factor. Anything else, an
unsigned, tampered or factor-less token included, is `AuthRefused`. A browser callback's code
is bound to its sign-in: it must carry the nonce `begin` made for that request (`authorize`
mints one), so a bearer token, or another sign-in's code, is not a callback code. It is not
registered as an entry point, so no deployment can select it by name.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import secrets
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field

from sortyard.auth import jws
from sortyard.auth.ports import (
    Assertion,
    AuthRefused,
    AuthRequest,
    Callback,
    Capabilities,
    Principal,
    SecondFactor,
)

ISSUER = "https://fake-issuer.sortyard.invalid"


@dataclass
class FakeProvider:
    key: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)
    issuer: str = ISSUER
    clock: Callable[[], float] = time.time
    second_factor: bool = True  # what `capabilities` declares

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(second_factor=self.second_factor, interactive=True)

    def issue(
        self,
        subject: str,
        *,
        factor: str | None,
        email: str | None = None,
        lifetime: int = 300,
        issuer: str | None = None,
        nonce: str | None = None,
    ) -> str:
        """A token this adapter will verify. `factor` is the second-factor method used for
        the sign-in, or None for a sign-in with none (which `complete` refuses)."""
        now = int(self.clock())
        claims = {
            "iss": issuer or self.issuer,
            "sub": subject,
            "iat": now,
            "exp": now + lifetime,
            "factor": factor,
            "email": email,
        }
        if nonce is not None:
            claims["nonce"] = nonce
        body = jws.b64url_encode(json.dumps(claims, sort_keys=True).encode())
        return f"fake.{body}.{self._mac(body)}"

    def authorize(self, request: AuthRequest, subject: str, *, factor: str | None) -> str:
        """The user signs in at the fake issuer: the callback code for `request`."""
        return self.issue(subject, factor=factor, nonce=request.nonce)

    def _mac(self, body: str) -> str:
        return jws.b64url_encode(hmac.new(self.key, body.encode(), hashlib.sha256).digest())

    def begin(self, redirect_uri: str, state: str) -> AuthRequest:
        query = urllib.parse.urlencode({"redirect_uri": redirect_uri, "state": state})
        return AuthRequest(
            url=f"{self.issuer}/authorize?{query}",
            redirect_uri=redirect_uri,
            state=state,
            nonce=secrets.token_urlsafe(16),
            code_verifier=secrets.token_urlsafe(32),
            created_at=dt.datetime.fromtimestamp(self.clock(), dt.UTC),
        )

    def complete(self, response: Callback | str) -> Assertion:
        if isinstance(response, Callback):
            if not hmac.compare_digest(response.state.encode(), response.request.state.encode()):
                raise AuthRefused("state_mismatch", "the callback's state is not this sign-in's")
            if response.error or not response.code:
                raise AuthRefused("issuer_refused", "the callback carries no code")
            token, nonce = response.code, response.request.nonce
        else:
            token, nonce = response, None
        parts = token.split(".") if isinstance(token, str) else []
        if len(parts) != 3 or parts[0] != "fake":
            raise AuthRefused("invalid_token", "not a token of the fake adapter")
        if not hmac.compare_digest(parts[2].encode(), self._mac(parts[1]).encode()):
            raise AuthRefused("invalid_signature", "the token is not signed by this adapter")
        try:
            claims = json.loads(jws.b64url_decode(parts[1]))
        except ValueError:
            raise AuthRefused("invalid_token", "the token's claims are not JSON") from None
        if nonce is not None:
            seen = claims.get("nonce")
            if not isinstance(seen, str) or not hmac.compare_digest(seen.encode(), nonce.encode()):
                raise AuthRefused("nonce_mismatch", "the callback's code is not this sign-in's")
        now = self.clock()
        if claims.get("iss") != self.issuer:
            raise AuthRefused("issuer_mismatch", f"token issuer {claims.get('iss')!r} is not ours")
        if not isinstance(claims.get("sub"), str) or not claims["sub"]:
            raise AuthRefused("invalid_token", "the token names no subject")
        if not isinstance(claims.get("exp"), int) or claims["exp"] <= now:
            raise AuthRefused("expired", "the token has expired")
        factor = claims.get("factor")
        if not isinstance(factor, str) or not factor:
            raise AuthRefused("second_factor_missing", "the sign-in asserted no second factor")
        issued = dt.datetime.fromtimestamp(claims["iat"], dt.UTC)
        return Assertion(
            principal=Principal(
                issuer=self.issuer,
                subject=claims["sub"],
                email=claims.get("email"),
                email_verified=None,
            ),
            second_factor=SecondFactor(True, factor, issued, "claim"),
            issued_at=issued,
            expires_at=dt.datetime.fromtimestamp(claims["exp"], dt.UTC),
        )
