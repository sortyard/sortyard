"""The token-verifying adapter (SY-DEC-028 (1).4, build entry 2): for providers that issue
signed tokens only. A bearer JWT is verified against the issuer's JWKS: signature by a key the
issuer publishes (looked up by `kid`, the set fetched again when an unknown `kid` appears, so a
rotation is followed), the configured issuer and audience, an algorithm from the allow-list
(`none` and HMAC are never on it), expiry and not-before. Then the second factor: the
deployer's claim mapping names one claim and the values that are evidence of a second factor
used for this sign-in; there is no default mapping and no value that is accepted unnamed.

Firebase Auth (`firebase()`) is the worked example: ID tokens only (issuer
`https://securetoken.google.com/<project>`; a session cookie, issuer
`https://session.firebase.google.com/<project>`, is refused by name), the factor in
`firebase.sign_in_second_factor`, and Identity Platform tenants from `firebase.tenant`: a
tenant not in the trusted list is refused, and the tenant is folded into the principal's issuer
(`<issuer>#<tenant>`) so the same `sub` in two tenants is two principals.

Settings (`from_settings`): `SORTYARD_AUTH_TOKEN_PRESET=firebase` with
`SORTYARD_AUTH_FIREBASE_PROJECT`; or, for any issuer, `SORTYARD_AUTH_TOKEN_ISSUER`,
`_AUDIENCE`, `_JWKS_URL`, `_ALGORITHMS` (comma-separated), `_SECOND_FACTOR_CLAIM` (a dotted
path) and `_SECOND_FACTOR_VALUES` (comma-separated); with either, `_TENANT_CLAIM` and
`_TRUSTED_TENANTS` (a JSON array of tenant ids, `""` for the project-level pool).

A configuration whose issuer is Firebase's is held to Firebase's rules however it was made
(`firebase()`, the preset or the generic settings): the ID-token issuer only (the session-cookie
issuer is never trusted), the project as audience, the `firebase.tenant` claim with trusted
tenants named, the session-cookie issuer refused by name, `securetoken`'s key set; and its
tokens must carry the audience as a string, `iat` and `auth_time`.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.client import HTTPMessage
from typing import IO, Any

from sortyard.auth import jws
from sortyard.auth.ports import (
    Assertion,
    AuthRefused,
    AuthRequest,
    Capabilities,
    NotInteractive,
    Principal,
    SecondFactor,
)

FIREBASE_JWKS_URL = (
    "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"
)
FIREBASE_SECOND_FACTORS = ("phone", "totp")
FIREBASE_ID_TOKEN_HOST = "securetoken.google.com"
FIREBASE_SESSION_COOKIE_HOST = "session.firebase.google.com"
FIREBASE_TENANT_CLAIM = "firebase.tenant"
FIREBASE_SECOND_FACTOR_CLAIM = "firebase.sign_in_second_factor"
PREFIX = "SORTYARD_AUTH_TOKEN_"

Fetch = Callable[[str], bytes]


class ConfigError(ValueError):
    """The adapter's configuration is incomplete or unsafe; it does not start."""


@dataclass(frozen=True)
class TokenConfig:
    issuer: str
    audience: str
    jwks_url: str
    algorithms: tuple[str, ...]
    # The second-factor claim mapping: a dotted path into the claims, and the values that are
    # evidence. Both required: nothing is evidence unless named here.
    second_factor_claim: str
    second_factor_values: tuple[str, ...]
    # When the sign-in happened (epoch seconds), reported as the factor's `at`.
    second_factor_at_claim: str | None = "auth_time"
    # Tenants: the claim that names one, and those trusted (`""` is the claim's absence, the
    # issuer's own pool). Unset claim: the issuer has one pool.
    tenant_claim: str | None = None
    trusted_tenants: tuple[str, ...] = ()
    # Issuers refused by name, with the reason (Firebase's session-cookie issuer).
    refused_issuers: Mapping[str, str] = field(default_factory=dict)
    leeway_seconds: int = 60
    # The key set is fetched again after this long, and on an unknown `kid` no more often
    # than every `jwks_min_refetch_seconds`.
    jwks_max_age_seconds: int = 3600
    jwks_min_refetch_seconds: int = 30

    def __post_init__(self) -> None:
        for name in ("issuer", "audience", "jwks_url", "second_factor_claim"):
            if not getattr(self, name):
                raise ConfigError(f"{name} is required")
        if not self.jwks_url.startswith("https://"):
            raise ConfigError("jwks_url must be https")
        if not self.algorithms:
            raise ConfigError("algorithms: the allow-list is empty")
        unsupported = sorted(set(self.algorithms) - jws.SUPPORTED)
        if unsupported:
            raise ConfigError(
                f"algorithms: {', '.join(unsupported)} not allowed "
                f"(allowed: {', '.join(sorted(jws.SUPPORTED))})"
            )
        if not self.second_factor_values or not all(self.second_factor_values):
            raise ConfigError("second_factor_values: name the values that are evidence")
        if self.tenant_claim and not self.trusted_tenants:
            raise ConfigError("trusted_tenants: a tenant claim needs the trusted tenant ids")
        if self.trusted_tenants and not self.tenant_claim:
            raise ConfigError("trusted_tenants: set tenant_claim too")
        self._check_firebase()

    @property
    def firebase_project(self) -> str | None:
        """The Firebase project whose ID tokens this configuration verifies, if any."""
        host = (urllib.parse.urlsplit(self.issuer).hostname or "").lower()
        if host != FIREBASE_ID_TOKEN_HOST:
            return None
        return self.issuer.removeprefix(f"https://{FIREBASE_ID_TOKEN_HOST}/")

    def _check_firebase(self) -> None:
        host = (urllib.parse.urlsplit(self.issuer).hostname or "").lower()
        if host == FIREBASE_SESSION_COOKIE_HOST:
            raise ConfigError("issuer: Firebase session cookies are refused, never trusted")
        project = self.firebase_project
        if project is None:
            return
        if (
            self.issuer != f"https://{FIREBASE_ID_TOKEN_HOST}/{project}"
            or not project
            or ("/" in project)
        ):
            raise ConfigError(
                f"issuer: a Firebase issuer is https://{FIREBASE_ID_TOKEN_HOST}/<project>"
            )
        if self.audience != project:
            raise ConfigError("audience: a Firebase ID token's audience is its project id")
        if self.jwks_url != FIREBASE_JWKS_URL:
            raise ConfigError(f"jwks_url: Firebase ID tokens are signed by {FIREBASE_JWKS_URL}")
        if self.tenant_claim != FIREBASE_TENANT_CLAIM:
            raise ConfigError(
                f"tenant_claim: Firebase needs {FIREBASE_TENANT_CLAIM} and the trusted tenants "
                '("" for the project-level pool)'
            )
        cookie = f"https://{FIREBASE_SESSION_COOKIE_HOST}/{project}"
        if self.refused_issuers.get(cookie) != "session_cookie":
            raise ConfigError(f"refused_issuers: Firebase refuses {cookie} as session_cookie")
        # The factor is Firebase's own claim, its values the factors it names: never another
        # claim (`firebase.sign_in_provider` says how the first factor was proved, not a second).
        if self.second_factor_claim != FIREBASE_SECOND_FACTOR_CLAIM:
            raise ConfigError(
                f"second_factor_claim: Firebase's second factor is {FIREBASE_SECOND_FACTOR_CLAIM}"
            )
        unknown = sorted(set(self.second_factor_values) - set(FIREBASE_SECOND_FACTORS))
        if unknown:
            raise ConfigError(
                f"second_factor_values: {', '.join(unknown)} is not a Firebase second factor "
                f"({', '.join(FIREBASE_SECOND_FACTORS)})"
            )


def firebase(
    project: str,
    trusted_tenants: tuple[str, ...] = ("",),
    second_factor_values: tuple[str, ...] = FIREBASE_SECOND_FACTORS,
    **overrides: Any,
) -> TokenConfig:
    """Firebase Auth ID tokens of `project` (Identity Platform MFA: plain Firebase Auth puts
    no second-factor claim in its tokens, so every one of them is refused)."""
    if not project:
        raise ConfigError("firebase: the project id is required")
    settings: dict[str, Any] = {
        "issuer": f"https://securetoken.google.com/{project}",
        "audience": project,
        "jwks_url": FIREBASE_JWKS_URL,
        "algorithms": ("RS256",),
        "second_factor_claim": FIREBASE_SECOND_FACTOR_CLAIM,
        "second_factor_values": second_factor_values,
        "tenant_claim": "firebase.tenant",
        "trusted_tenants": trusted_tenants,
        "refused_issuers": {f"https://session.firebase.google.com/{project}": "session_cookie"},
    }
    return TokenConfig(**{**settings, **overrides})


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect is followed only to another https URL: the keys come over TLS or not at all."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urllib.parse.urlsplit(newurl).scheme.lower() != "https":
            raise urllib.error.HTTPError(newurl, code, "redirect away from https", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_HttpsOnlyRedirects)


def _fetch(url: str) -> bytes:
    if urllib.parse.urlsplit(url).scheme.lower() != "https":
        raise ValueError("the key set is fetched over https only")
    request = urllib.request.Request(url, headers={"User-Agent": "sortyard-auth"})
    with _OPENER.open(request, timeout=10) as response:
        body: bytes = response.read(1 << 20)
        return body


class KeySet:
    """An issuer's JWKS by `kid`, cached, fetched again when old or on an unknown `kid`.

    Keys are trusted for `jwks_max_age_seconds` after the fetch that last succeeded, never
    longer: when the set cannot be fetched again by then (unreachable, not a key set), the old
    keys are dropped and every token is refused until a fetch succeeds. Fetches, successful or
    not, are at most one per `jwks_min_refetch_seconds`.

    Those ages are measured on a monotonic clock, never the wall clock: a wall clock set back
    would make old keys look fresh and a throttled fetch look recent. A clock that still reads
    earlier than a fetch it recorded is distrusted all the same: the keys are dropped and the
    set fetched again.
    """

    def __init__(self, config: TokenConfig, fetch: Fetch, clock: Callable[[], float]) -> None:
        self._config, self._fetch, self._clock = config, fetch, clock
        self._keys: dict[str, dict[str, Any]] = {}
        self._fetched_at: float | None = None  # the last successful fetch
        self._attempted_at: float | None = None  # the last fetch, successful or not
        self._lock = threading.Lock()

    def _refresh(self, now: float) -> None:
        self._attempted_at = now
        try:
            document = json.loads(self._fetch(self._config.jwks_url))
        except Exception:  # unreachable or not JSON: the keys we had age out as they would
            return
        keys = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(keys, list):
            return
        self._keys = {
            key["kid"]: key
            for key in keys
            if isinstance(key, dict) and isinstance(key.get("kid"), str)
        }
        self._fetched_at = now

    def get(self, kid: str) -> dict[str, Any] | None:
        with self._lock:
            now, config = self._clock(), self._config
            if any(t is not None and now < t for t in (self._fetched_at, self._attempted_at)):
                self._keys, self._fetched_at, self._attempted_at = {}, None, None
            stale = (
                self._fetched_at is None or now - self._fetched_at >= config.jwks_max_age_seconds
            )
            may_fetch = (
                self._attempted_at is None
                or now - self._attempted_at >= config.jwks_min_refetch_seconds
            )
            if may_fetch and (stale or kid not in self._keys):
                self._refresh(now)
            if self._fetched_at is None or now - self._fetched_at >= config.jwks_max_age_seconds:
                self._keys = {}
            return self._keys.get(kid)


def _path(claims: Mapping[str, Any], dotted: str) -> Any:
    value: Any = claims
    for part in dotted.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def _number(claims: Mapping[str, Any], name: str) -> float | None:
    value = claims.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise AuthRefused("malformed", f"{name} is not a number")
    try:
        seconds = float(value)
        if not math.isfinite(seconds):
            raise ValueError(seconds)
        _at(seconds)
    except (OverflowError, OSError, ValueError) as error:
        raise AuthRefused("malformed", f"{name} is not a time") from error
    return seconds


def _at(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


class TokenVerifyingProvider:
    """The AuthProvider for signed bearer tokens. No browser flow: `begin` raises."""

    capabilities = Capabilities(interactive=False, second_factor=True)

    def __init__(
        self,
        config: TokenConfig,
        fetch: Fetch = _fetch,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """`clock` is the wall clock tokens' times are checked against; `monotonic` measures
        the key set's age and fetch interval, so a wall clock set back cannot extend them."""
        self.config = config
        self._clock = clock
        self._keys = KeySet(config, fetch, monotonic)

    def begin(self, redirect_uri: str, state: str) -> AuthRequest:
        raise NotInteractive("the token-verifying adapter has no browser flow")

    def complete(self, presented: str) -> Assertion:
        config = self.config
        token = jws.parse(presented.removeprefix("Bearer ").strip())
        alg = token.header.get("alg")
        if not isinstance(alg, str) or alg not in config.algorithms:
            raise AuthRefused("algorithm_not_allowed", f"alg {alg!r} is not in the allow-list")
        if "crit" in token.header:
            raise AuthRefused("malformed", "a critical header extension is not understood")
        # Refused by name before any key lookup: a refusal only, never an acceptance.
        issuer = token.claims.get("iss")
        if isinstance(issuer, str) and issuer in config.refused_issuers:
            raise AuthRefused(config.refused_issuers[issuer], f"issuer {issuer!r}")
        kid = token.header.get("kid")
        key = self._keys.get(kid) if isinstance(kid, str) else None
        if key is None:
            raise AuthRefused("unknown_kid", f"kid {kid!r} is not in the issuer's key set")
        jws.verify(token, alg, key)
        claims = token.claims

        if issuer != config.issuer:
            raise AuthRefused("wrong_issuer", f"issuer {issuer!r}")
        audience = claims.get("aud")
        firebase_token = config.firebase_project is not None
        # A Firebase ID token's audience is the project id, a string; elsewhere a list may hold it.
        audiences = audience if isinstance(audience, list) and not firebase_token else [audience]
        if config.audience not in audiences:
            raise AuthRefused("wrong_audience", f"audience {audience!r}")
        now, leeway = self._clock(), config.leeway_seconds
        expires = _number(claims, "exp")
        if expires is None:
            raise AuthRefused("missing_claim", "exp")
        if now >= expires + leeway:
            raise AuthRefused("expired", f"expired at {_at(expires).isoformat()}")
        not_before = _number(claims, "nbf")
        issued = _number(claims, "iat")
        if firebase_token:
            for name in ("iat", "auth_time"):
                if _number(claims, name) is None:
                    raise AuthRefused("missing_claim", name)
        for name, value in (("nbf", not_before), ("iat", issued)):
            if value is not None and value > now + leeway:
                raise AuthRefused("not_yet_valid", f"{name} is in the future")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise AuthRefused("missing_claim", "sub")

        principal_issuer = config.issuer
        if config.tenant_claim:
            found = _path(claims, config.tenant_claim)
            tenant = "" if found is None else found
            if not isinstance(tenant, str) or tenant not in config.trusted_tenants:
                raise AuthRefused("untrusted_tenant", f"{config.tenant_claim} {tenant!r}")
            if tenant:
                principal_issuer = f"{config.issuer}#{tenant}"

        method = _path(claims, config.second_factor_claim)
        if method is None:
            raise AuthRefused("no_second_factor", f"{config.second_factor_claim} is absent")
        if not isinstance(method, str) or method not in config.second_factor_values:
            raise AuthRefused(
                "no_second_factor",
                f"{config.second_factor_claim} {method!r} is not an accepted value "
                f"({', '.join(config.second_factor_values)})",
            )
        at = (
            _number(claims, config.second_factor_at_claim)
            if config.second_factor_at_claim
            else None
        )
        if at is not None and at > now + leeway:
            raise AuthRefused("not_yet_valid", f"{config.second_factor_at_claim} is in the future")

        display, email = claims.get("name"), claims.get("email")
        verified = claims.get("email_verified")
        return Assertion(
            principal=Principal(
                issuer=principal_issuer,
                subject=subject,
                display_name=display if isinstance(display, str) else None,
                email=email if isinstance(email, str) else None,
                email_verified=verified if isinstance(verified, bool) else None,
            ),
            second_factor=SecondFactor(
                asserted=True,
                method=method,
                at=_at(at) if at is not None else None,
                source="claim",
            ),
            issued_at=_at(issued if issued is not None else now),
            expires_at=_at(expires),
        )


def _list(value: str | None) -> tuple[str, ...]:
    return tuple(item.strip() for item in (value or "").split(",") if item.strip())


def config_from_settings(environ: Mapping[str, str] = os.environ) -> TokenConfig:
    def get(name: str) -> str | None:
        return environ.get(PREFIX + name) or None

    tenants: tuple[str, ...] = ()
    if (raw := get("TRUSTED_TENANTS")) is not None:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ConfigError(f"{PREFIX}TRUSTED_TENANTS is not a JSON array") from error
        if not isinstance(parsed, list) or not all(isinstance(t, str) for t in parsed):
            raise ConfigError(f"{PREFIX}TRUSTED_TENANTS is not a JSON array of strings")
        tenants = tuple(parsed)
    preset = get("PRESET")
    if preset == "firebase":
        values = _list(get("SECOND_FACTOR_VALUES")) or FIREBASE_SECOND_FACTORS
        if not tenants:
            raise ConfigError(
                f'{PREFIX}TRUSTED_TENANTS is required (a JSON array; "" is the project-level pool)'
            )
        return firebase(environ.get("SORTYARD_AUTH_FIREBASE_PROJECT", ""), tenants, values)
    if preset is not None:
        raise ConfigError(f"{PREFIX}PRESET={preset!r}: the only preset is firebase")
    return TokenConfig(
        issuer=get("ISSUER") or "",
        audience=get("AUDIENCE") or "",
        jwks_url=get("JWKS_URL") or "",
        algorithms=_list(get("ALGORITHMS")),
        second_factor_claim=get("SECOND_FACTOR_CLAIM") or "",
        second_factor_values=_list(get("SECOND_FACTOR_VALUES")),
        tenant_claim=get("TENANT_CLAIM"),
        trusted_tenants=tenants,
    )


def from_settings(environ: Mapping[str, str] = os.environ) -> TokenVerifyingProvider:
    """The entry point (`sortyard.auth_providers`, name `token`)."""
    return TokenVerifyingProvider(config_from_settings(environ))
