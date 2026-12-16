"""A strict fake adapter, for tests (SY-DEC-028 build entry 1).

It answers only what it can verify: a token it signed itself (HMAC-SHA256 under its own key),
unexpired, naming an issuer and subject, and carrying a second factor. Anything else, an
unsigned, tampered or factor-less token included, is `AuthRefused`. A browser callback's code
is bound to its sign-in: it must carry the nonce `begin` made for that request (`authorize`
mints one), so a bearer token, or another sign-in's code, is not a callback code. It is not
registered as an entry point, so no deployment can select it by name.

Step-up (SY-DEC-042 (4).5): it has a step-up rule (`step_up`, the acr `STEP_UP_ACR`) unless
told otherwise. `begin` with a `Reauth` puts `prompt=login`, `max_age` and `acr_values` in its
URL and remembers the request by its nonce; the code `issue`/`authorize` then mints for that
nonce carries a fresh `auth_time` and the step-up acr. It can be told to ignore reauth (it
answers its earlier sign-in: an `auth_time` from before the request), to omit `auth_time` (the
time falls back to `iat`), or to model a remembered device (fresh `auth_time`, factor evidence,
no step-up acr). An ordinary sign-in carries a fresh `auth_time` and no step-up acr.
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
    AtSource,
    AuthRefused,
    AuthRequest,
    Callback,
    Capabilities,
    Principal,
    Reauth,
    SecondFactor,
)

ISSUER = "https://fake-issuer.sortyard.invalid"
STEP_UP_ACR = "https://fake-issuer.sortyard.invalid/acr/step-up"
#: How long before now the earlier sign-in an issuer ignoring reauth answers was.
STALE_SECONDS = 3600


@dataclass
class FakeProvider:
    key: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)
    issuer: str = ISSUER
    clock: Callable[[], float] = time.time
    second_factor: bool = True  # what `capabilities` declares
    step_up: bool = True  # whether it has a step-up rule
    ignore_reauth: bool = False
    omit_auth_time: bool = False
    remembered_device: bool = False
    # The step-up requests begun, by nonce.
    reauths: dict[str, Reauth] = field(default_factory=dict, repr=False)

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
        the sign-in, or None for a sign-in with none (which `complete` refuses). For the nonce
        of a step-up request, its `auth_time` and `acr` are as the fake is told (module doc)."""
        now = int(self.clock())
        claims: dict[str, object] = {
            "iss": issuer or self.issuer,
            "sub": subject,
            "iat": now,
            "exp": now + lifetime,
            "factor": factor,
            "email": email,
        }
        # The sign-in's own moment, at the clock's full precision: a whole second would put a
        # factor presented after a step-up request before it.
        auth_time: float | None = self.clock()
        acr: str | None = None
        if nonce is not None:
            claims["nonce"] = nonce
            if nonce in self.reauths and not self.remembered_device:
                acr = STEP_UP_ACR
                if self.ignore_reauth:
                    auth_time = now - STALE_SECONDS
        if self.omit_auth_time:
            auth_time = None
        if auth_time is not None:
            claims["auth_time"] = auth_time
        if acr is not None:
            claims["acr"] = acr
        body = jws.b64url_encode(json.dumps(claims, sort_keys=True).encode())
        return f"fake.{body}.{self._mac(body)}"

    def authorize(self, request: AuthRequest, subject: str, *, factor: str | None) -> str:
        """The user signs in at the fake issuer: the callback code for `request`."""
        return self.issue(subject, factor=factor, nonce=request.nonce)

    def _mac(self, body: str) -> str:
        return jws.b64url_encode(hmac.new(self.key, body.encode(), hashlib.sha256).digest())

    def begin(self, redirect_uri: str, state: str, reauth: Reauth | None = None) -> AuthRequest:
        params = {"redirect_uri": redirect_uri, "state": state}
        nonce = secrets.token_urlsafe(16)
        if reauth is not None:
            if not self.step_up:
                raise AuthRefused("step_up_unavailable", "the fake has no step-up rule")
            params["prompt"] = "login"
            params["max_age"] = str(int(reauth.max_age.total_seconds()))
            params["acr_values"] = STEP_UP_ACR
            self.reauths[nonce] = reauth
        query = urllib.parse.urlencode(params)
        return AuthRequest(
            url=f"{self.issuer}/authorize?{query}",
            redirect_uri=redirect_uri,
            state=state,
            nonce=nonce,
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
        auth_time = claims.get("auth_time")
        at = issued
        source: AtSource = "issued_at"
        if isinstance(auth_time, int | float) and not isinstance(auth_time, bool):
            at, source = dt.datetime.fromtimestamp(auth_time, dt.UTC), "auth_time"
            if self.step_up and claims.get("acr") == STEP_UP_ACR:
                source = "factor"
        return Assertion(
            principal=Principal(
                issuer=self.issuer,
                subject=claims["sub"],
                email=claims.get("email"),
                email_verified=None,
            ),
            second_factor=SecondFactor(True, factor, at, "claim", at_source=source),
            issued_at=issued,
            expires_at=dt.datetime.fromtimestamp(claims["exp"], dt.UTC),
        )
