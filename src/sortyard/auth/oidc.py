"""The generic OIDC adapter (SY-DEC-028 (1).4): discovery document, authorization-code flow
with PKCE (S256), ID-token validation against the issuer's JWKS, and the issuer's
second-factor evidence rule (`sortyard.auth.evidence`).

Okta, Keycloak, Entra (v2.0) and Google go through it; the deployer configures the rule
(there is none by default, so an adapter without one refuses to start). It talks HTTP on the
standard library, as the GitHub and Kubernetes clients do, and keeps no state between `begin`
and `complete`: the caller keeps the `AuthRequest` server side and hands it back.

Configuration (`from_environ`):

- `SORTYARD_AUTH_OIDC_ISSUER`: the issuer URL, exactly as its discovery document states it
  (https; plain http only for a loopback host, for local test issuers).
- `SORTYARD_AUTH_OIDC_CLIENT_ID`, and `SORTYARD_AUTH_OIDC_CLIENT_SECRET` for a confidential
  client (unset: a public client, PKCE alone).
- `SORTYARD_AUTH_OIDC_EVIDENCE`: the second-factor evidence rule, JSON
  (`{"rule": "amr_mfa", "provider": "entra", "source": "<issuer documentation URL>"}`).
- `SORTYARD_AUTH_OIDC_SCOPES` (default `openid email profile`),
  `SORTYARD_AUTH_OIDC_ALGORITHMS` (default `RS256`), and `SORTYARD_AUTH_OIDC_CLAIMS`: a JSON
  `claims` request parameter (Google: request `amr` this way).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sortyard.auth import jws
from sortyard.auth.evidence import EvidenceRule
from sortyard.auth.ports import (
    Assertion,
    AuthConfigError,
    AuthRefused,
    AuthRequest,
    Callback,
    Capabilities,
    Principal,
)

ENV_PREFIX = "SORTYARD_AUTH_OIDC_"
TIMEOUT = 10.0
# How long a begun sign-in may wait for its callback, and the clock skew allowed on tokens.
REQUEST_TTL = dt.timedelta(minutes=10)
LEEWAY = 60
MAX_BODY = 1 << 20


def _is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _check_url(url: str, what: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    secure = parsed.scheme == "https" or (parsed.scheme == "http" and _is_loopback(parsed.hostname))
    if secure and parsed.hostname:
        return url
    raise AuthConfigError(f"{what} {url!r} must be an https URL (http only on a loopback host)")


def _http_json(
    url: str, data: Mapping[str, str] | None = None, headers: Mapping[str, str] | None = None
) -> Any:
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    request = urllib.request.Request(url, data=body, headers={"Accept": "application/json"})
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            raw = response.read(MAX_BODY + 1)
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            payload = json.loads(error.read(4096))
            if isinstance(payload, dict) and isinstance(payload.get("error"), str):
                detail = f" ({payload['error'][:80]})"
        except (ValueError, OSError):
            pass
        raise AuthRefused("issuer_error", f"{url} answered {error.code}{detail}") from None
    except (urllib.error.URLError, OSError) as error:
        raise AuthRefused("issuer_unreachable", f"{url} could not be reached: {error}") from None
    if len(raw) > MAX_BODY:
        raise AuthRefused("issuer_error", f"{url} answered more than {MAX_BODY} bytes")
    try:
        return json.loads(raw)
    except ValueError:
        raise AuthRefused("issuer_error", f"{url} did not answer JSON") from None


@dataclass
class OidcProvider:
    """One OIDC issuer and client. `evidence` is required: without a rule nothing is
    accepted, so construction refuses."""

    issuer: str
    client_id: str
    evidence: EvidenceRule | None
    client_secret: str | None = field(default=None, repr=False)
    scopes: tuple[str, ...] = ("openid", "email", "profile")
    algorithms: tuple[str, ...] = ("RS256",)
    claims_request: Mapping[str, Any] | None = None
    clock: Callable[[], float] = time.time
    _discovery: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _keys: list[dict[str, Any]] | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.evidence is None:
            raise AuthConfigError(
                f"no second-factor evidence rule is configured for issuer {self.issuer!r}; "
                "there is no default rule (SY-DEC-028 (1).4)"
            )
        _check_url(self.issuer, "issuer")
        if not self.client_id:
            raise AuthConfigError("the OIDC client id is not configured")
        if "openid" not in self.scopes:
            raise AuthConfigError("the OIDC scopes must include openid")
        bad = set(self.algorithms) - jws.SUPPORTED
        if not self.algorithms or bad:
            raise AuthConfigError(
                f"OIDC algorithms {sorted(bad) or '(none)'} are not supported; "
                f"allowed: {', '.join(sorted(jws.SUPPORTED))}"
            )

    @property
    def capabilities(self) -> Capabilities:
        return Capabilities(second_factor=True, interactive=True)

    # Discovery and keys.

    def discovery(self) -> dict[str, Any]:
        if self._discovery is None:
            url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
            document = _http_json(url)
            if not isinstance(document, dict) or document.get("issuer") != self.issuer:
                seen = document.get("issuer") if isinstance(document, dict) else None
                raise AuthRefused(
                    "issuer_mismatch",
                    f"discovery document names issuer {seen!r}, not {self.issuer!r}",
                )
            for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                value = document.get(name)
                if not isinstance(value, str):
                    raise AuthRefused("issuer_error", f"discovery document has no {name}")
                try:
                    _check_url(value, name)
                except AuthConfigError as error:
                    raise AuthRefused("issuer_error", str(error)) from None
            methods = document.get("code_challenge_methods_supported")
            if isinstance(methods, list) and "S256" not in methods:
                raise AuthRefused("issuer_error", "the issuer does not support PKCE S256")
            self._discovery = document
        return self._discovery

    def _jwks(self, refresh: bool = False) -> list[dict[str, Any]]:
        if self._keys is None or refresh:
            document = _http_json(str(self.discovery()["jwks_uri"]))
            keys = document.get("keys") if isinstance(document, dict) else None
            if not isinstance(keys, list):
                raise AuthRefused("issuer_error", "the issuer's JWKS has no keys")
            self._keys = [key for key in keys if isinstance(key, dict)]
        return self._keys

    # The port.

    def begin(self, redirect_uri: str, state: str) -> AuthRequest:
        if not state or len(state) < 16:
            raise ValueError("state must be an unguessable value of at least 16 characters")
        _check_url(redirect_uri, "redirect_uri")
        verifier = secrets.token_urlsafe(48)
        challenge = jws.b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
        nonce = secrets.token_urlsafe(24)
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if self.claims_request:
            params["claims"] = json.dumps(self.claims_request, separators=(",", ":"))
        endpoint = str(self.discovery()["authorization_endpoint"])
        joiner = "&" if urllib.parse.urlsplit(endpoint).query else "?"
        return AuthRequest(
            url=endpoint + joiner + urllib.parse.urlencode(params),
            redirect_uri=redirect_uri,
            state=state,
            nonce=nonce,
            code_verifier=verifier,
            created_at=dt.datetime.fromtimestamp(self.clock(), dt.UTC),
        )

    def complete(self, response: Callback | str) -> Assertion:
        if not isinstance(response, Callback):
            raise AuthRefused(
                "not_supported",
                "the OIDC adapter completes a browser sign-in only; a bearer token is for the "
                "token-verifying adapter",
            )
        request = response.request
        if not hmac.compare_digest(response.state.encode(), request.state.encode()):
            raise AuthRefused("state_mismatch", "the callback's state is not this sign-in's")
        now = dt.datetime.fromtimestamp(self.clock(), dt.UTC)
        if now - request.created_at > REQUEST_TTL:
            raise AuthRefused("expired", "the sign-in waited too long for its callback")
        if response.error:
            raise AuthRefused("issuer_refused", f"the issuer answered {response.error[:80]!r}")
        if not response.code:
            raise AuthRefused("invalid_callback", "the callback carries no code")
        form = {
            "grant_type": "authorization_code",
            "code": response.code,
            "redirect_uri": request.redirect_uri,
            "code_verifier": request.code_verifier,
            "client_id": self.client_id,
        }
        if self.client_secret:
            form["client_secret"] = self.client_secret
        tokens = _http_json(str(self.discovery()["token_endpoint"]), data=form)
        id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
        if not isinstance(id_token, str):
            raise AuthRefused("invalid_token", "the token endpoint answered no id_token")
        return self.verify_id_token(id_token, nonce=request.nonce)

    def verify_id_token(self, token: str, nonce: str) -> Assertion:
        """The assertion of a verified ID token: signature, issuer, audience, expiry, nonce,
        then the evidence rule. Anything else raises `AuthRefused`."""
        try:
            claims, _ = jws.verify(token, self._jwks(), self.algorithms)
        except AuthRefused as refused:
            if refused.code != "unknown_key":
                raise
            claims, _ = jws.verify(token, self._jwks(refresh=True), self.algorithms)
        now = self.clock()
        if claims.get("iss") != self.issuer:
            raise AuthRefused("issuer_mismatch", f"token issuer {claims.get('iss')!r} is not ours")
        audience = claims.get("aud")
        audiences = audience if isinstance(audience, list) else [audience]
        if self.client_id not in audiences:
            raise AuthRefused("audience_mismatch", "the token is not for this client")
        if len(audiences) > 1 and claims.get("azp") != self.client_id:
            raise AuthRefused("audience_mismatch", "a token for several audiences names no azp")
        if "azp" in claims and claims.get("azp") != self.client_id:
            raise AuthRefused("audience_mismatch", "the token's azp is another client")
        exp, iat = _number(claims.get("exp")), _number(claims.get("iat"))
        if exp is None or iat is None:
            raise AuthRefused("invalid_token", "the token lacks a numeric exp or iat")
        if exp <= now - LEEWAY:
            raise AuthRefused("expired", "the token has expired")
        if iat > now + LEEWAY:
            raise AuthRefused("invalid_token", "the token is issued in the future")
        token_nonce = claims.get("nonce")
        if not isinstance(token_nonce, str) or not hmac.compare_digest(
            token_nonce.encode(), nonce.encode()
        ):
            raise AuthRefused("nonce_mismatch", "the token's nonce is not this sign-in's")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise AuthRefused("invalid_token", "the token names no subject")
        assert self.evidence is not None
        factor = self.evidence.evaluate(claims)
        email = claims.get("email")
        verified = claims.get("email_verified")
        name = claims.get("name")
        return Assertion(
            principal=Principal(
                issuer=self.issuer,
                subject=subject,
                display_name=name if isinstance(name, str) else None,
                email=email if isinstance(email, str) else None,
                email_verified=verified if isinstance(verified, bool) else None,
            ),
            second_factor=factor,
            issued_at=dt.datetime.fromtimestamp(iat, dt.UTC),
            expires_at=dt.datetime.fromtimestamp(exp, dt.UTC),
        )


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def from_environ(environ: Mapping[str, str] = os.environ) -> OidcProvider:
    """The adapter the `oidc` entry point opens, from `SORTYARD_AUTH_OIDC_*`."""

    def get(name: str) -> str:
        return environ.get(ENV_PREFIX + name, "").strip()

    claims: Any = None
    if get("CLAIMS"):
        try:
            claims = json.loads(get("CLAIMS"))
        except ValueError:
            raise AuthConfigError(f"{ENV_PREFIX}CLAIMS is not JSON") from None
        if not isinstance(claims, dict):
            raise AuthConfigError(f"{ENV_PREFIX}CLAIMS must be a JSON object")
    if not get("ISSUER"):
        raise AuthConfigError(f"{ENV_PREFIX}ISSUER is not set")
    return OidcProvider(
        issuer=get("ISSUER"),
        client_id=get("CLIENT_ID"),
        client_secret=get("CLIENT_SECRET") or None,
        evidence=EvidenceRule.parse(get("EVIDENCE") or None),
        scopes=tuple(get("SCOPES").split()) or ("openid", "email", "profile"),
        algorithms=tuple(get("ALGORITHMS").replace(",", " ").split()) or ("RS256",),
        claims_request=claims,
    )
