"""The token-verifying adapter (SY-DEC-028 (1).4, build entry 2): for providers that issue
signed tokens only. A bearer JWT is verified against the issuer's JWKS: signature by a key the
issuer publishes (looked up by `kid`, the set fetched again when an unknown `kid` appears, so a
rotation is followed), the configured issuer and audience (a token naming several audiences
authorized for ours by `azp`, each of the others one the deployer trusts; an `azp`
naming another party refused whatever the audiences), an algorithm from
the allow-list (`none` and HMAC are never on it), expiry and not-before. Then the second factor: the
deployer's claim mapping names one claim and the values that are evidence of a second factor
used for this sign-in; there is no default mapping and no value that is accepted unnamed.

Firebase Auth (`firebase()`) is the worked example: ID tokens only (issuer
`https://securetoken.google.com/<project>`; a session cookie, issuer
`https://session.firebase.google.com/<project>`, is refused by name), the factor in
`firebase.sign_in_second_factor`, and Identity Platform tenants from `firebase.tenant`: a
tenant not in the trusted list is refused, and the tenant is folded into the principal's issuer
(`<issuer>#<tenant>`) so the same `sub` in two tenants is two principals. No configured issuer
may contain `#`, so a tenant-qualified issuer is never another configuration's plain one.

Settings (`from_settings`): `SORTYARD_AUTH_TOKEN_PRESET=firebase` with
`SORTYARD_AUTH_FIREBASE_PROJECT`; or, for any issuer, `SORTYARD_AUTH_TOKEN_ISSUER`,
`_AUDIENCE`, `_JWKS_URL`, `_ALGORITHMS` (comma-separated), `_SECOND_FACTOR_CLAIM` (a dotted
path), `_SECOND_FACTOR_VALUES` (comma-separated) and, required when the claim is `acr`,
`_SECOND_FACTOR_DOCUMENTATION` (the https URL where the issuer documents those values as a
second factor), `_TRUSTED_AUDIENCES` (comma-separated: the audiences a token may name beside
ours); with either, `_TENANT_CLAIM` and
`_TRUSTED_TENANTS` (a JSON array of tenant ids, `""` for the project-level pool).

A configuration whose issuer is Firebase's is held to Firebase's rules however it was made
(`firebase()`, the preset or the generic settings): the ID-token issuer only (the session-cookie
issuer is never trusted), the project as audience, the `firebase.tenant` claim with trusted
tenants named, the session-cookie issuer refused by name, `securetoken`'s key set, RS256
alone, `auth_time` as the factor's time; and its tokens must carry the audience as a string,
`iat` and `auth_time`, neither in the future.

Likewise every configuration upholds the named providers' refusals (SY-DEC-028 (1).4-(1).5):
a Microsoft Entra or Google issuer's factor is the `amr` claim, a list holding `mfa` (Entra's
beside a first-factor method of its own: `mfa` alone, the Temporary Access Pass shape, is
refused), never another claim or value; a WorkOS or GitHub Actions issuer is refused. WorkOS
on a custom AuthKit domain is known by its paths and client id in the configuration, and by
its object ids and key names in a token. Entra or Google on a domain of its own is known by its
key set (host, or Entra's `/discovery/keys` path), and in a token by Entra's `tid` or a Google
OAuth client in `azp`/`aud`: such a token is held to the `amr` rule beside the deployer's.
Any other `amr` mapping needs methods of two factor kinds (known, held, inherent), or `mfa`
when the configuration names the issuer's documentation of it: two methods of one kind, as
`hwk` and `swk`, are one factor. A documentation reference is an https URL naming a host.
No claim every token carries alike (`iss`, `aud`, `sub`, the times and ids, the tenant claim)
is mapped as the factor, and a tenant claim present as `null` or `""` names no tenant: only
its absence is the project-level pool.
"""

from __future__ import annotations

import json
import math
import os
import re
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

from sortyard.auth import signature
from sortyard.auth.evidence import policy_reference
from sortyard.auth.ports import (
    Assertion,
    AtSource,
    AuthRefused,
    AuthRequest,
    Capabilities,
    NotInteractive,
    Principal,
    Reauth,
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
# Firebase signs its ID tokens with RS256 only: no other algorithm is a Firebase ID token's.
FIREBASE_ALGORITHMS = ("RS256",)
PREFIX = "SORTYARD_AUTH_TOKEN_"

# SY-DEC-028 (1).4: every acceptance path upholds the named providers' refusal conditions of
# (1).5, whatever rule the deployer configures; a generic rule never overrides them. An
# issuer of these is held to its provider's rule however it was configured.
ENTRA_HOSTS = frozenset(
    {
        "login.microsoftonline.com",
        "login.microsoft.com",
        "login.windows.net",
        "sts.windows.net",
        "sts.chinacloudapi.cn",
        "login.microsoftonline.de",
        "login.microsoftonline.us",
        "login.chinacloudapi.cn",
        "login.partner.microsoftonline.cn",
    }
)
ENTRA_HOST_SUFFIXES = (".ciamlogin.com", ".b2clogin.com")
GOOGLE_HOSTS = frozenset({"accounts.google.com"})
# An issuer on a domain of its own (Entra External ID's custom URL domains, a proxy) is still
# Entra's or Google's when its keys are: by the key set's host, or Entra's key-set path.
_ENTRA_KEYS_PATH = re.compile(r"/discovery/(?:v2\.0/)?keys/?$", re.IGNORECASE)
_GOOGLE_KEYS = ("www.googleapis.com", re.compile(r"/oauth2/v[13]/certs/?$", re.IGNORECASE))
# And a token is Entra's by its tenant id (`tid`, a GUID), Google's by its OAuth client
# (`azp` or `aud` under apps.googleusercontent.com), whatever its issuer was configured as.
_GUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
_GOOGLE_CLIENT_SUFFIX = ".apps.googleusercontent.com"
# Entra's `mfa` counts only beside a first-factor method of the token's own: `mfa` alone (the
# Temporary Access Pass shape) is one factor presented as two.
ENTRA_FIRST_FACTORS = ("pwd", "rsa", "wia", "fido")
# Providers whose second factor no claim of theirs reports: refused, never configured.
WORKOS = "WorkOS reports no second factor in its tokens"
GITHUB = "GitHub's tokens are for Actions workloads, not people"
UNREPORTABLE_HOSTS = {
    "api.workos.com": WORKOS,
    "token.actions.githubusercontent.com": GITHUB,
}
# WorkOS Connect and AuthKit advertise issuers (and serve their key sets) on AuthKit domains;
# GitHub Enterprise Cloud with data residency issues Actions tokens on its ghe.com hosts.
UNREPORTABLE_HOST_SUFFIXES = {".authkit.app": WORKOS, ".ghe.com": GITHUB}
# GitHub Enterprise Server issues Actions tokens on the enterprise's own host, any hostname:
# its issuer is `https://<host>/_services/token`, its key set below that path.
_GITHUB_PATH = re.compile(r"/_services/token(?:/|$)", re.IGNORECASE)
# And an Actions token is GitHub's by the workflow claims it carries, whatever its issuer.
_GITHUB_CLAIMS = ("job_workflow_ref", "workflow_ref", "runner_environment")


def _unreportable(host: str) -> str | None:
    """Why an issuer or key-set host of a provider that reports no second factor is refused."""
    if host in UNREPORTABLE_HOSTS:
        return UNREPORTABLE_HOSTS[host]
    for suffix, reason in UNREPORTABLE_HOST_SUFFIXES.items():
        if host.endswith(suffix) or host == suffix[1:]:
            return reason
    return None


# A WorkOS custom AuthKit domain is any hostname the deployer owns, so WorkOS is also known by
# what it puts on every domain: its object ids (a type prefix and a ULID: `client_01H...`), the
# User Management issuer path `/user_management/client_...` and the key-set path
# `/sso/jwks/...`, and in its tokens the client (`aud`, `azp`, `client_id`), session (`sid`),
# organization (`org_id`) and user (`sub`) ids.
_ULID = r"[0-9A-HJKMNP-TV-Z]{26}"
_WORKOS_ID = re.compile(rf"(?:client|session|org|user)_{_ULID}", re.IGNORECASE)
# WorkOS's signing keys are named `sso_oidc_key_pair_<ULID>`, on every domain.
_WORKOS_KID = re.compile(rf"sso_oidc_key_pair_{_ULID}", re.IGNORECASE)
_WORKOS_CLIENT = re.compile(rf"client_{_ULID}", re.IGNORECASE)
_WORKOS_PATHS = (
    re.compile(r"/user_management/client_", re.IGNORECASE),
    re.compile(r"/sso/jwks(?:/|$)", re.IGNORECASE),
)
_WORKOS_CLAIMS = {
    "aud": ("client",),
    "azp": ("client",),
    "client_id": ("client",),
    "sid": ("session",),
    "org_id": ("org",),
    "sub": ("user", "client"),
}


def _unreportable_url(url: str) -> str | None:
    """Why a URL whose path is one WorkOS (on any domain, its own or a custom one) or GitHub
    Enterprise Server's Actions (on the enterprise's host) serves is refused, if it is."""
    path = urllib.parse.urlsplit(url if "://" in url else f"//{url}").path
    if any(pattern.search(path) for pattern in _WORKOS_PATHS):
        return WORKOS
    if _GITHUB_PATH.search(path):
        return GITHUB
    return None


def _github_claim(claims: Mapping[str, Any]) -> str | None:
    """The GitHub Actions workflow claim the token carries, if any: such a token is a
    workload's, whatever its issuer."""
    for name in _GITHUB_CLAIMS:
        if name in claims:
            return name
    return None


def _workos_claim(claims: Mapping[str, Any]) -> str | None:
    """The claim that names a WorkOS object id, if any: such a token is WorkOS's, whatever its
    issuer's hostname."""
    for name, kinds in _WORKOS_CLAIMS.items():
        value = claims.get(name)
        values = value if isinstance(value, list) else [value]
        for item in values:
            if not isinstance(item, str) or _WORKOS_ID.fullmatch(item) is None:
                continue
            if item.split("_", 1)[0].lower() in kinds:
                return name
    return None


AMR_CLAIM, AMR_MFA = "amr", "mfa"

# RFC 8176's methods by the factor each proves (NIST SP 800-63B: something known, held, or
# that the user is). Two factors are two kinds: two methods of one kind (`hwk` and `swk`, two
# keys held) are one factor; a method of no kind here (`mca`, `rba`, `geo`, `user`, `wia`, or
# one of the issuer's own naming) proves none.
AMR_FACTOR_KINDS: Mapping[str, str] = {
    **dict.fromkeys(("pwd", "pin", "kba"), "knowledge"),
    **dict.fromkeys(("hwk", "swk", "otp", "sms", "tel", "sc", "pop"), "possession"),
    **dict.fromkeys(("fpt", "face", "iris", "retina", "vbm"), "inherence"),
}

# Claims that say what a token is, not how its user signed in (RFC 7519 §4.1, OpenID Connect
# Core §2 and the providers' ids): in every token alike, their values fixed by the
# configuration (`iss` is the issuer, `aud` the audience), none is evidence of a factor.
STRUCTURAL_CLAIMS = frozenset(
    {
        "iss", "sub", "aud", "exp", "nbf", "iat", "jti", "auth_time", "nonce", "azp",
        "at_hash", "c_hash", "s_hash", "sid", "tid", "oid", "client_id", "typ", "cnf",
        "scope", "scp", "ver", "email", "email_verified", "name", "user_id",
        "appid", "uti", "rh", "idtyp", "upn", "unique_name", "preferred_username", "hd",
    }
)  # fmt: skip

# `acr` names an assurance level whose meaning is the issuer's own: a generic rule taking it as
# a second factor records where the issuer documents that value as one.
ACR_CLAIM = "acr"


def _host_provider(host: str) -> str | None:
    if host in ENTRA_HOSTS or host.endswith(ENTRA_HOST_SUFFIXES):
        return "entra"
    if host in GOOGLE_HOSTS:
        return "google"
    return None


def _claims_provider(claims: Mapping[str, Any]) -> str | None:
    """`entra` or `google` when the token's own claims say whose it is."""
    tid = claims.get("tid")
    if isinstance(tid, str) and _GUID.fullmatch(tid.strip()):
        return "entra"
    for name in ("azp", "aud"):
        value = claims.get(name)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and item.strip().lower().endswith(_GOOGLE_CLIENT_SUFFIX):
                return "google"
    return None


def _issuer_host(issuer: str) -> str:
    """The issuer's host, lower-cased (Google's issuer may come without a scheme)."""
    found = urllib.parse.urlsplit(issuer if "://" in issuer else f"//{issuer}").hostname
    return (found or "").lower()


_HOST_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")


def _documentation_url(value: str) -> bool:
    """Whether `value` is an https URL naming a host (a DNS name of two labels or more, no
    user info, a readable port): `https://`, `https:///docs` or `https://x y/` name none."""
    if not value.isprintable() or any(c.isspace() for c in value):
        return False
    try:
        parts = urllib.parse.urlsplit(value)
        parts.port  # noqa: B018 -- raises on an unreadable port
    except ValueError:
        return False
    if parts.scheme != "https" or "@" in parts.netloc:
        return False
    host = (parts.hostname or "").removesuffix(".")
    labels = host.split(".")
    return len(labels) >= 2 and all(_HOST_LABEL.fullmatch(label) for label in labels)


@dataclass(frozen=True)
class Fetched:
    """A key-set response: its body and the HTTP headers that say how long it may be cached."""

    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)
    # Each redirect followed to it, in order: its status and its cache headers. The keys are
    # cached under the URL first asked for, so each hop's freshness bounds theirs too.
    redirects: tuple[tuple[int, Mapping[str, str]], ...] = ()


# A fetch returns the body alone (no cache headers: the configured lifetime applies) or with
# its headers.
Fetch = Callable[[str], "bytes | Fetched"]


# TokenConfig's lists of names: each a tuple of strings, matched whole.
_NAME_LISTS = ("algorithms", "second_factor_values", "trusted_tenants", "trusted_audiences")


# TokenConfig's timing settings, each in seconds, with its least and greatest allowed value.
_TIMING_BOUNDS = (
    ("leeway_seconds", 0, 300),
    ("jwks_max_age_seconds", 1, 86400),
    ("jwks_min_refetch_seconds", 0, 86400),
)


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
    # When the sign-in happened (epoch seconds), reported as the factor's `at`. Never `iat`:
    # a token reissued later carries a new `iat` over its old authentication.
    second_factor_at_claim: str | None = "auth_time"
    # Where the issuer documents the mapped value as a second factor (an https URL naming a
    # host): required when the claim is `acr`, whose values mean what the issuer says they do,
    # and when a generic `amr` mapping accepts `mfa`, which is two factors only as the issuer
    # documents it.
    second_factor_documentation: str | None = None
    # Tenants: the claim that names one, and those trusted (`""` is the claim's absence, the
    # issuer's own pool). Unset claim: the issuer has one pool.
    tenant_claim: str | None = None
    trusted_tenants: tuple[str, ...] = ()
    # The other audiences a token may name beside ours (OpenID Connect Core 1.0, 3.1.3.7: an
    # ID token naming an audience the client does not trust is refused). Empty: ours alone.
    trusted_audiences: tuple[str, ...] = ()
    # Issuers refused by name, with the reason (Firebase's session-cookie issuer).
    refused_issuers: Mapping[str, str] = field(default_factory=dict)
    leeway_seconds: int = 60
    # The key set is fetched again after this long, and on an unknown `kid` no more often
    # than every `jwks_min_refetch_seconds`.
    jwks_max_age_seconds: int = 3600
    jwks_min_refetch_seconds: int = 30
    # The step-up rule (SY-DEC-042 (4).5): the `acr` the issuer emits only when a second factor
    # is presented in that authentication, and the issuer policy (an https reference) it relies
    # on. Unset: the adapter offers no step-up.
    step_up_acr: str | None = None
    step_up_policy: str | None = None

    def __post_init__(self) -> None:
        # Each list is a list of names, each matched whole: a bare string would be matched by
        # substring (`"" in "tenant-a"`, `"a" in "tenant-a"`), trusting what it never named.
        for name in _NAME_LISTS:
            value = getattr(self, name)
            if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
                raise ConfigError(f"{name}: a list of names, not {type(value).__name__}")
            if not all(isinstance(entry, str) for entry in value):
                raise ConfigError(f"{name}: each entry is a name (a string)")
            object.__setattr__(self, name, tuple(value))
        self._check_timing()
        if not isinstance(self.refused_issuers, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in self.refused_issuers.items()
        ):
            raise ConfigError("refused_issuers: a mapping of issuer to reason")
        for name in ("issuer", "audience", "jwks_url", "second_factor_claim"):
            if not getattr(self, name):
                raise ConfigError(f"{name} is required")
        if not self.jwks_url.startswith("https://"):
            raise ConfigError("jwks_url must be https")
        # `#` separates the issuer from the tenant in a principal's issuer (`<issuer>#<tenant>`):
        # an issuer holding one could name another issuer's tenant, so none may (an OpenID
        # issuer has no fragment either).
        if "#" in self.issuer:
            raise ConfigError("issuer: an issuer identifier may not contain '#'")
        if not self.algorithms:
            raise ConfigError("algorithms: the allow-list is empty")
        if not all(isinstance(a, str) and a for a in self.trusted_audiences):
            raise ConfigError("trusted_audiences: name each trusted audience")
        if self.audience in self.trusted_audiences:
            raise ConfigError("trusted_audiences: the configured audience is not a co-audience")
        unsupported = sorted(set(self.algorithms) - signature.SUPPORTED)
        if unsupported:
            raise ConfigError(
                f"algorithms: {', '.join(unsupported)} not allowed "
                f"(allowed: {', '.join(sorted(signature.SUPPORTED))})"
            )
        if not self.second_factor_values or not all(self.second_factor_values):
            raise ConfigError("second_factor_values: name the values that are evidence")
        if self.tenant_claim and not self.trusted_tenants:
            raise ConfigError("trusted_tenants: a tenant claim needs the trusted tenant ids")
        if self.trusted_tenants and not self.tenant_claim:
            raise ConfigError("trusted_tenants: set tenant_claim too")
        self._check_firebase()
        self._check_documentation()
        self._check_step_up()

    def _check_step_up(self) -> None:
        if self.second_factor_at_claim == "iat":
            raise ConfigError(
                "second_factor_at_claim: iat is when the token was issued, not when the factor "
                "was presented (a reissued token carries a new iat over its old sign-in)"
            )
        if self.step_up_acr is None and self.step_up_policy is None:
            return
        if not isinstance(self.step_up_acr, str) or not self.step_up_acr.strip():
            raise ConfigError(
                "step_up_acr: the value the issuer emits only when a second factor is "
                "presented in that authentication"
            )
        if not policy_reference(self.step_up_policy):
            raise ConfigError(
                "step_up_policy: a step-up rule names the issuer policy it relies on (an https "
                "reference)"
            )
        if self.second_factor_at_claim != "auth_time":
            raise ConfigError("step_up_acr: a step-up rule reads the factor's time from auth_time")
        if self.amr_provider is not None:
            raise ConfigError(
                f"step_up_acr: not offered for {self.amr_provider}: its table row offers no "
                "step-up rule yet (SY-DEC-042 (4).5)"
            )

    @property
    def step_up(self) -> bool:
        return self.step_up_acr is not None

    def _check_timing(self) -> None:
        # Each a finite number of seconds within its bound: an infinite or NaN leeway would let
        # every expired or future-dated token through (`now >= inf` is never true, nor is any
        # comparison with NaN), an infinite key-set age would keep a retired key forever.
        for name, low, high in _TIMING_BOUNDS:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"{name}: a number of seconds, not {type(value).__name__}")
            if not math.isfinite(value) or not low <= value <= high:
                raise ConfigError(f"{name}: between {low} and {high} seconds")
        if self.jwks_min_refetch_seconds > self.jwks_max_age_seconds:
            raise ConfigError("jwks_min_refetch_seconds: no longer than jwks_max_age_seconds")

    def _check_structural(self) -> None:
        # A claim that says what the token is (who issued it, for whom, when, about whom, in
        # which tenant) is in every token alike, its value fixed by this configuration: mapped
        # as the factor, every valid token would assert one. None is a claim to map, nor any
        # path into one.
        claim, tenant = self.second_factor_claim, self.tenant_claim
        overlaps_tenant = tenant is not None and (
            claim == tenant or claim.startswith(f"{tenant}.") or tenant.startswith(f"{claim}.")
        )
        if claim.split(".", 1)[0] in STRUCTURAL_CLAIMS or overlaps_tenant:
            raise ConfigError(
                f"second_factor_claim: {self.second_factor_claim!r} is a claim every token "
                "carries alike (issuer, audience, subject, times, ids, tenant); it is no "
                "evidence of a second factor"
            )
        # Nor is a value this configuration names the token by (its issuer, audience, a trusted
        # audience or tenant), under whatever claim: an issuer writing it there writes it into
        # every token alike.
        identities = {self.issuer, self.audience, *self.trusted_audiences}
        identities.update(t for t in self.trusted_tenants if t)
        named = sorted(identities.intersection(self.second_factor_values))
        if named:
            raise ConfigError(
                "second_factor_values: "
                f"{', '.join(map(repr, named))} names the issuer, an audience or a tenant; it "
                "is no evidence of a second factor"
            )
        if self.second_factor_at_claim and self.second_factor_at_claim == self.second_factor_claim:
            raise ConfigError("second_factor_at_claim: the factor's time is not the factor")

    def _check_documentation(self) -> None:
        self._check_structural()
        # `amr` and `acr` are read whole, by their own rules: a path into either (`amr.method`,
        # `acr.level`) would assert a factor past those rules, so none is a claim to map.
        head = self.second_factor_claim.split(".", 1)[0]
        if head in (AMR_CLAIM, ACR_CLAIM) and self.second_factor_claim != head:
            raise ConfigError(
                f"second_factor_claim: {self.second_factor_claim!r} is a path into {head}; "
                f"map {head} itself"
            )
        documentation = self.second_factor_documentation
        if documentation is not None and not _documentation_url(documentation):
            raise ConfigError(
                "second_factor_documentation: the issuer's documentation's https URL, naming "
                "its host"
            )
        if self.second_factor_claim == ACR_CLAIM and not documentation:
            raise ConfigError(
                f"second_factor_documentation: an {ACR_CLAIM} value is a second factor only as "
                "the issuer documents it; name that documentation (an https URL)"
            )
        if (
            self.second_factor_claim == AMR_CLAIM
            and AMR_MFA in self.second_factor_values
            and self.amr_provider is None
            and not documentation
        ):
            raise ConfigError(
                f"second_factor_documentation: a generic issuer's {AMR_MFA!r} is two factors "
                "only as the issuer documents it; name that documentation (an https URL)"
            )

    @property
    def firebase_project(self) -> str | None:
        """The Firebase project whose ID tokens this configuration verifies, if any."""
        host = (urllib.parse.urlsplit(self.issuer).hostname or "").lower()
        if host != FIREBASE_ID_TOKEN_HOST:
            return None
        return self.issuer.removeprefix(f"https://{FIREBASE_ID_TOKEN_HOST}/")

    @property
    def amr_provider(self) -> str | None:
        """`entra` or `google` when the issuer is theirs: the factor is `amr` holding `mfa`."""
        provider = _host_provider(_issuer_host(self.issuer))
        if provider is not None:
            return provider
        # The key set's: an issuer of any name whose keys are Entra's or Google's is theirs.
        keys_host = _issuer_host(self.jwks_url)
        keys_path = urllib.parse.urlsplit(self.jwks_url).path
        provider = _host_provider(keys_host)
        if provider is not None:
            return provider
        if _ENTRA_KEYS_PATH.search(keys_path):
            return "entra"
        google_host, google_path = _GOOGLE_KEYS
        if keys_host == google_host and google_path.search(keys_path):
            return "google"
        return None

    def _check_providers(self) -> None:
        # By the issuer's host, or the key set's: an issuer on a domain of its own whose
        # tokens WorkOS signs is WorkOS's all the same.
        for name, host in (
            ("issuer", _issuer_host(self.issuer)),
            ("jwks_url", _issuer_host(self.jwks_url)),
        ):
            reason = _unreportable(host)
            if reason is not None:
                raise ConfigError(f"{name}: {reason}; refused, never trusted")
        # On a custom AuthKit domain, or a GitHub Enterprise Server's host, the host names
        # nothing: WorkOS's and GitHub's paths (and WorkOS's client ids) do.
        for name in ("issuer", "jwks_url"):
            reason = _unreportable_url(getattr(self, name))
            if reason is not None:
                raise ConfigError(f"{name}: {reason}; refused, never trusted")
        if _WORKOS_CLIENT.fullmatch(self.audience):
            raise ConfigError(f"audience: a WorkOS client id; {WORKOS}; refused, never trusted")
        provider = self.amr_provider
        if provider is None:
            return
        # Entra and Google report the factor in `amr` only: no other claim, and no value but
        # `mfa` (Entra's `acrs`, an `acr`, or a scalar claim of the deployer's naming, never).
        if self.second_factor_claim != AMR_CLAIM or set(self.second_factor_values) != {AMR_MFA}:
            raise ConfigError(
                f"second_factor_claim: {provider}'s second factor is {AMR_CLAIM} holding "
                f"{AMR_MFA!r} (second_factor_values: {AMR_MFA})"
            )

    def _check_firebase(self) -> None:
        self._check_providers()
        host = _issuer_host(self.issuer)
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
        if self.trusted_audiences:
            raise ConfigError("trusted_audiences: a Firebase ID token has one audience")
        if tuple(sorted(set(self.algorithms))) != FIREBASE_ALGORITHMS:
            raise ConfigError(
                f"algorithms: Firebase ID tokens are {', '.join(FIREBASE_ALGORITHMS)} only"
            )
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
        # When the factor was used is the sign-in's `auth_time`, never another claim.
        if self.second_factor_at_claim != "auth_time":
            raise ConfigError("second_factor_at_claim: Firebase's sign-in time is auth_time")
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
        "algorithms": FIREBASE_ALGORITHMS,
        "second_factor_claim": FIREBASE_SECOND_FACTOR_CLAIM,
        "second_factor_values": second_factor_values,
        "tenant_claim": "firebase.tenant",
        "trusted_tenants": trusted_tenants,
        "refused_issuers": {f"https://session.firebase.google.com/{project}": "session_cookie"},
    }
    return TokenConfig(**{**settings, **overrides})


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """No redirect is followed by urllib: `_fetch` follows each itself, as a new request. urllib's
    would carry the first request's headers to the next host (`Proxy-Authorization`, set for
    the first hop's proxy, included) and read the redirect's whole body before following it."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None  # the redirect is raised as an HTTPError, its body unread


class _PlainProxies(urllib.request.ProxyHandler):
    """The environment's proxies, but no `https://` (or other) proxy URL: urllib speaks to a
    proxy in the clear whatever its scheme, so a proxy configured for TLS would see its
    credentials and CONNECT sent unencrypted. Such a proxy is refused, the fetch with it."""

    def proxy_open(self, req: urllib.request.Request, proxy: str, type: str) -> Any:
        scheme = urllib.parse.urlsplit(proxy).scheme.lower() if "://" in proxy else "http"
        if scheme != "http":
            raise urllib.error.URLError(
                f"a {scheme}:// proxy is refused: urllib reaches a proxy in the clear only"
            )
        return super().proxy_open(req, proxy, type)


_OPENER = urllib.request.build_opener(_PlainProxies(), _NoRedirects)

_MAX_BODY = 1 << 20
_MAX_REDIRECTS = 5
_REDIRECTS = (301, 302, 303, 307, 308)


def _fetch(url: str) -> Fetched:
    """The key set at `url`, over https only: each redirect followed as a new request (to an
    https URL alone, at most `_MAX_REDIRECTS`), its body never read; the set's body read to
    `_MAX_BODY` bytes at most."""
    redirects: list[tuple[int, Mapping[str, str]]] = []
    for _ in range(_MAX_REDIRECTS + 1):
        if urllib.parse.urlsplit(url).scheme.lower() != "https":
            raise ValueError("the key set is fetched over https only")
        request = urllib.request.Request(url, headers={"User-Agent": "sortyard-auth"})
        try:
            response = _OPENER.open(request, timeout=10)
        except urllib.error.HTTPError as error:
            location = error.headers.get("Location") if error.headers else None
            error.close()
            if error.code not in _REDIRECTS or not location:
                raise
            # The redirect's own freshness is kept: it says how long the URL first asked for
            # may be taken to lead to the keys (`no-store` on it, not a moment after).
            redirects.append((error.code, _cache_headers(error.headers)))
            url = urllib.parse.urljoin(url, location.strip())
            continue
        with response:
            fetched = _read(response)
        return Fetched(fetched.body, fetched.headers, tuple(redirects))
    raise ValueError("the key set is fetched over too many redirects")


def _read(response: Any) -> Fetched:
    body: bytes = response.read(_MAX_BODY + 1)
    if len(body) > _MAX_BODY:
        raise ValueError("the key set is larger than allowed")
    return Fetched(body, _cache_headers(response.headers))


def _cache_headers(message: Any) -> dict[str, str]:
    """The response's fields that say how long it may be cached, each repeated field joined."""
    headers: dict[str, str] = {}
    for name in ("Cache-Control", "Age", "Expires", "Date"):
        values = [value.strip() for value in message.get_all(name) or ()]
        if not values:
            continue
        if name in ("Expires", "Date"):
            # A date holds commas of its own, so repeated fields are not joined into one
            # list: the same date twice is that date, differing ones are no date at all
            # (`_http_date` reads no list, so the response's age or freshness is unknown).
            values = list(dict.fromkeys(values))
        headers[name] = ", ".join(values)
    return headers


# RFC 9111 §1.2.2: a delta-seconds past 2**31 is taken as 2**31 (and a huge one is no error).
_MAX_DELTA = 2**31


def _seconds(value: str) -> int | None:
    value = value.strip().strip('"')
    if not (value.isascii() and value.isdigit()):
        return None
    digits = value.lstrip("0")
    return _MAX_DELTA if len(digits) > 10 else min(int(digits or "0"), _MAX_DELTA)


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH = "|".join(_MONTHS)
_DAY = "Mon|Tue|Wed|Thu|Fri|Sat|Sun"
_DAY_NAME = "Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"
_TIME = r"(?P<h>\d{2}):(?P<mi>\d{2}):(?P<s>\d{2})"
_HTTP_DATES = (
    # IMF-fixdate: Sun, 06 Nov 1994 08:49:37 GMT
    re.compile(rf"(?:{_DAY}), (?P<d>\d{{2}}) (?P<mo>{_MONTH}) (?P<y>\d{{4}}) {_TIME} GMT"),
    # obsolete RFC 850: Sunday, 06-Nov-94 08:49:37 GMT
    re.compile(rf"(?:{_DAY_NAME}), (?P<d>\d{{2}})-(?P<mo>{_MONTH})-(?P<y>\d{{2}}) {_TIME} GMT"),
    # obsolete asctime: Sun Nov  6 08:49:37 1994
    re.compile(rf"(?:{_DAY}) (?P<mo>{_MONTH}) (?P<d>[ \d]\d) {_TIME} (?P<y>\d{{4}})"),
)


def _http_date(value: str, now: float | None = None) -> float | None:
    """An HTTP-date's epoch seconds (RFC 9110 §5.6.7: one date in one of its three formats,
    nothing before or after it); None for anything else, a list of dates included. A permissive
    parser reads the first date of `d1 , d2` and ignores the rest: this one reads none."""
    for pattern in _HTTP_DATES:
        match = pattern.fullmatch(value.strip(" \t"))
        if match is None:
            continue
        year = int(match["y"])
        if len(match["y"]) == 2:
            # RFC 9110 §5.6.7: a two-digit year more than 50 years ahead is the past century's.
            this_year = datetime.fromtimestamp(time.time() if now is None else now, UTC).year
            year += this_year - this_year % 100
            if year > this_year + 50:
                year -= 100
        try:
            found = datetime(
                year,
                _MONTHS.index(match["mo"]) + 1,
                int(match["d"].strip()),
                int(match["h"]),
                int(match["mi"]),
                int(match["s"]),
                tzinfo=UTC,
            )
        except ValueError:
            return None
        return found.timestamp()
    return None


def _age(value: str) -> int | None:
    """The Age header's seconds; None when unreadable, or given more than once with different
    values (the fetch joins repeated headers with commas)."""
    values = {_seconds(part) for part in value.split(",")}
    return values.pop() if len(values) == 1 and None not in values else None


def _cache_directives(value: str) -> dict[str, set[str | None]] | None:
    """Cache-Control's directives by name (RFC 9111 §5.2), each with its values (None for a
    directive given without one); None when the header cannot be read. A comma or `=` inside
    a quoted-string is part of that value, never a separator: `ext="x, max-age=99999"` is
    one directive, `ext`, whatever its value looks like."""
    directives: dict[str, set[str | None]] = {}
    parts: list[tuple[str, str | None]] = []
    i, n = 0, len(value)
    while i <= n:
        # One directive: a token, then optionally `=` and a token or a quoted-string.
        j = i
        while j < n and value[j] not in ',="':
            j += 1
        if j < n and value[j] == '"':
            return None  # a quote inside a directive's name
        name = value[i:j].strip()
        argument: str | None = None
        if j < n and value[j] == "=":
            k = j + 1
            while k < n and value[k] in " \t":
                k += 1
            if k < n and value[k] == '"':
                chars: list[str] = []
                k += 1
                while True:
                    if k >= n:
                        return None  # an unterminated quoted-string
                    if value[k] == "\\":
                        if k + 1 >= n:
                            return None
                        chars.append(value[k + 1])
                        k += 2
                    elif value[k] == '"':
                        k += 1
                        break
                    else:
                        chars.append(value[k])
                        k += 1
                argument = "".join(chars)
                while k < n and value[k] in " \t":
                    k += 1
                if k < n and value[k] != ",":
                    return None  # text after a quoted-string, before the next comma
                j = k
            else:
                end = value.find(",", k)
                end = n if end < 0 else end
                argument = value[k:end].strip()
                if '"' in argument or "=" in argument:
                    return None
                j = end
        if name:
            parts.append((name.lower(), argument))
        elif argument is not None:
            return None  # a value with no directive's name
        i = j + 1
    for name, argument in parts:
        directives.setdefault(name, set()).add(argument)
    return directives


EXPIRED = -1.0
"""`response_lifetime` of a response that was already stale when received, or whose age or
freshness cannot be read: it is not used at all, not even for the lookup that fetched it."""


def response_lifetime(
    headers: Mapping[str, str],
    received: float | None = None,
    delay: float = 0.0,
    cap: float | None = None,
) -> float | None:
    """How long the response may be reused from when it was requested: `response_freshness`'s
    remaining freshness, or 0 when the response is fresh but may not be reused."""
    found = response_freshness(headers, received, delay, cap)
    if found is None:
        return None
    remaining, reusable = found
    return remaining if remaining < 0 or reusable else 0.0


def response_freshness(
    headers: Mapping[str, str],
    received: float | None = None,
    delay: float = 0.0,
    cap: float | None = None,
) -> tuple[float, bool] | None:
    """How long the response is fresh from when it was requested, from its headers (RFC
    9111 §4.2, a private cache) and `cap`, the longest the caller allows any response, and
    whether it may be reused at all.

    Its freshness lifetime is `max-age`, else `Expires` less `Date`, never more than `cap`
    (`cap` alone when the headers name none); from it is taken the response's age when
    received (§4.2.3): the larger of its `Age` plus the `delay` between request and response,
    and `received` (the wall clock then, now when not given) less its `Date`. The rest is
    returned (never more, even when the response may not be reused: its keys serve no one past
    it), with whether it may be reused; or, as the remaining freshness:

    EXPIRED: that age is the whole lifetime or more, so the response was stale on arrival; or
    a directive, `Age`, `Date` or `Expires` cannot be read or is given twice with different
    values (its age or freshness unknown, never assumed). `no-store` and `no-cache` change
    none of this: a response stale on arrival is stale whatever else it says.
    0, not reusable: a freshness lifetime of 0 on a response no older than the request itself
    (no `Age` above 0, Date's one-second resolution allowed): it serves only the lookups the
    fetch was made for, at once. `no-store` and `no-cache` make a response not reusable, and
    keep its remaining freshness.
    None: the headers say nothing and there is no `cap`."""
    # The time since its Date counts toward its age always: without the reading of when it was
    # received, Age alone would leave a response held anywhere but in a cache (Age 0) fresh.
    if received is None:
        received = time.time()
    found: dict[str, str] = {}
    for name, value in headers.items():
        # The same field given twice under names differing only in case: one value, or the
        # response's age or freshness is unknown (never the last copy's, nor the smaller).
        if found.setdefault(name.lower(), value) != value:
            return EXPIRED, False
    directives = _cache_directives(found.get("cache-control", ""))
    if directives is None:
        return EXPIRED, False
    no_reuse = "no-store" in directives or "no-cache" in directives
    if not (no_reuse or cap is not None or "max-age" in directives or "expires" in found):
        return None
    age = _age(found["age"]) if "age" in found else 0
    if age is None:
        return EXPIRED, False
    date = None
    if "date" in found:
        date = _http_date(found["date"], received)
        if date is None:
            return EXPIRED, False
    delay = max(0.0, delay)
    initial_age = age + delay
    if date is not None and received is not None:
        initial_age = max(initial_age, received - date)
    freshness = math.inf if cap is None else max(0.0, float(cap))
    if "max-age" in directives:
        values = directives["max-age"]
        max_age = _seconds(next(iter(values)) or "") if len(values) == 1 else None
        if max_age is None:
            return EXPIRED, False
        freshness = min(freshness, float(max_age))
    elif "expires" in found:
        # RFC 9111 §5.3: an invalid Expires is a time in the past.
        expires = _http_date(found["expires"], received)
        if expires is None or date is None:
            return EXPIRED, False
        from_expires = expires - date
        if from_expires < 0:
            return EXPIRED, False
        freshness = min(freshness, from_expires)
    if freshness == 0:
        # Stale the moment it was made: usable only if it was made for this request.
        # An Age above 0 is a cache's stored copy: stale, whatever its Date says.
        return (EXPIRED if age > 0 or initial_age > delay + 1 else 0.0), False
    if initial_age >= freshness:
        return EXPIRED, False
    return freshness - initial_age, not no_reuse


# Redirects a cache may store without being told how long (RFC 9110 §15.4: heuristically
# cacheable); any other redirect is followed anew each time unless its headers say otherwise.
_PERMANENT_REDIRECTS = (301, 308)


def _chain_freshness(
    response: Fetched, received: float, delay: float, cap: float
) -> tuple[float, bool] | None:
    """`response_freshness` of the keys reached through `response.redirects`: the least of
    every hop's remaining freshness and the final response's, reusable only when every hop is.
    A redirect stale when received, or unreadable, makes the keys so (EXPIRED); a `no-store`
    or `no-cache` redirect, or a temporary one naming no freshness of its own (`max-age`,
    `Expires`), lets them serve only the lookups this fetch was made for."""
    found = response_freshness(response.headers, received, delay, cap)
    for status, headers in response.redirects:
        if found is None or found[0] < 0:
            return found
        hop = response_freshness(headers, received, delay, cap)
        if hop is None or hop[0] < 0:
            return hop
        remaining, reusable = hop
        if status not in _PERMANENT_REDIRECTS:
            fields = {name.lower(): value for name, value in headers.items()}
            directives = _cache_directives(fields.get("cache-control", "")) or {}
            if "max-age" not in directives and "expires" not in fields:
                reusable = False
        found = (min(found[0], remaining), found[1] and reusable)
    return found


_AT_ONCE = 1.0
"""How long after it arrives a response of no freshness (`max-age=0`) still serves the lookups
it was fetched for: the one second of `Date`'s resolution, as `response_freshness` allows."""


@dataclass(frozen=True)
class _Check:
    """`KeySet._admit`'s answer when the token must first be tried under `key`, the last set's
    key for its `kid`: done with the lock released, never holding it."""

    key: dict[str, Any]


class KeySet:
    """An issuer's JWKS by `kid`, cached, fetched again when old or on an unknown `kid`.

    Keys are trusted for `jwks_max_age_seconds` after the fetch that last succeeded, or for
    less when that response's cache headers say so (`max-age`, `Expires`, `no-cache`), or a
    redirect's on the way to it (`_chain_freshness`), less the response's age when received,
    never longer: keys fetched for a verification serve
    that verification even when the issuer says not to cache them, and none after. A
    response already stale when received, or whose age cannot be read, is not used at all,
    not even for the verification that fetched it. When the set cannot be fetched again by
    then (unreachable, not a key set, stale), the old keys are dropped and every token is
    refused until a fetch succeeds.

    A `kid` is only a claim until its signature is checked, and the set must be fetched
    before it can be, so fetches are bounded however many unauthenticated requests ask for
    them. At most one fetch is in flight, made outside the lock: a lookup with a fresh key
    never waits for the network. A lookup that needs the set waits for the next fetch to
    *begin* after it arrived (never one already in flight, whose response may predate it)
    and is served by that fetch's keys, which serve every lookup waiting on it (while they
    live, when they have a lifetime: a lookup resuming after it has none): so with
    `no-store` or `no-cache` any number of requests, forged or not, make at most one fetch
    at a time between them, and a valid one is always served by a fetch made for it, never
    held back by a forged one. A fetch for a `kid` the last fetched set did not name (a
    rotation, or a forgery), or for a token that would not be accepted under the key that set
    gave its `kid` (a forgery, a key replaced under its `kid`, or a well-signed token refused
    for its claims: expired, another audience...), is in addition at most one per
    `jwks_min_refetch_seconds`, a budget of its own that only a token the set's key would
    accept never spends: so a forged or replayed token, whatever `kid` it names, does not
    fetch freely. That trial of an untrusted token's signature is made outside the lock, as a
    fetch is: no lookup, however costly its token is to check, holds up another.
    After a fetch fails, none is made for `jwks_min_refetch_seconds`; only the issuer, not a
    token, makes a fetch fail.
    A lookup is admitted (fresh keys, the failure cooldown, the unknown kids' budget) when it
    arrives and again before it begins any fetch, however long it waited on one in flight:
    lookups queued behind a fetch that failed, or that left fresh keys, fetch nothing more.

    Those ages are measured on a monotonic clock, never the wall clock: a wall clock set back
    would make old keys look fresh and a throttled fetch look recent. A clock that still reads
    earlier than a fetch it recorded is distrusted all the same: the keys are dropped and the
    set fetched again.
    """

    def __init__(
        self,
        config: TokenConfig,
        fetch: Fetch,
        clock: Callable[[], float],
        wall: Callable[[], float] = time.time,
    ) -> None:
        """`clock` is monotonic; `wall` is read only to age a response by its `Date`."""
        self._config, self._fetch, self._clock, self._wall = config, fetch, clock, wall
        self._keys: dict[str, dict[str, Any]] = {}
        # The last set fetched, kept past its lifetime only to tell a kid's forged signature
        # from a real one before fetching; None until a fetch succeeds (an empty set is a set).
        self._named: dict[str, dict[str, Any]] | None = None
        self._fetched_at: float | None = None  # the last successful fetch
        self._lifetime: float = 0.0  # how long it is trusted
        self._failed_at: float | None = None  # the last failed fetch
        self._unknown_at: float | None = None  # the last fetch for a kid not in `_named`
        self._lock = threading.Lock()
        self._done_cv = threading.Condition(self._lock)
        self._started = 0  # fetches begun; the latest is in flight while `_fetching`
        self._fetching = False
        self._done = 0  # fetches finished
        self._served: dict[str, dict[str, Any]] = {}  # the keys the latest finished fetch got
        self._served_at: float = 0.0  # when that fetch began
        self._served_until: float = 0.0  # and the monotonic reading they serve no lookup from

    def _download(self, now: float) -> tuple[dict[str, dict[str, Any]], float, bool, float]:
        """Fetch and read the set (no state touched, no lock held): its keys, their remaining
        freshness, whether they may be reused and when (monotonic) it arrived, or an exception
        when it is unreachable, not a key set, or stale when received."""
        response = self._fetch(self._config.jwks_url)
        received, arrived = self._wall(), self._clock()
        delay = arrived - now
        if not isinstance(response, Fetched):
            response = Fetched(response)
        document = json.loads(response.body)
        keys = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(keys, list):
            raise ValueError("not a key set")
        published = {
            key["kid"]: key
            for key in keys
            if isinstance(key, dict) and isinstance(key.get("kid"), str)
        }
        try:
            found = _chain_freshness(
                response, received, delay, float(self._config.jwks_max_age_seconds)
            )
        except Exception:  # headers that cannot be read: the response's age is unknown
            found = None
        if found is None or found[0] < 0:
            raise ValueError("stale when received")  # not even for this verification
        return published, found[0], found[1], arrived

    def _refresh(self, charged: bool) -> None:
        """Make fetch number `_started` (the lock held on entry and on return, released while
        fetching), `charged` to the unknown kids' budget or not. The keys, their time and
        their lifetime are published together, or none."""
        now = self._clock()
        number = self._started
        outcome: tuple[dict[str, dict[str, Any]], float, bool, float] | None = None
        self._lock.release()
        try:
            try:
                outcome = self._download(now)
            except Exception:  # unreachable, not a key set or stale: the keys we had age out
                outcome = None
        finally:
            self._lock.acquire()
            # The cooldowns run from when the fetch ended, not began: a fetch slower than the
            # interval leaves its full cooldown after it all the same.
            ended = self._clock()
            if charged:
                self._unknown_at = ended
            if outcome is None:
                self._failed_at, self._served = ended, {}
                self._served_at = self._served_until = now
            else:
                published, remaining, reusable, arrived = outcome
                self._keys, self._named, self._fetched_at = published, published, now
                self._lifetime = remaining if reusable else 0.0
                self._failed_at, self._served = None, published
                # Its waiters are held to its freshness even when it may not be cached.
                self._served_at = now
                # Keys of no freshness live only for the moment they arrive: Date's one-second
                # resolution, as `response_freshness` allows them, and not a moment more.
                self._served_until = now + remaining if remaining > 0 else arrived + _AT_ONCE
            self._done, self._fetching = number, False
            self._done_cv.notify_all()

    def _admit(
        self,
        kid: str,
        checked: tuple[dict[str, Any], bool] | None,
        check: bool = False,
    ) -> dict[str, Any] | bool | _Check | None:
        """Whether a lookup may fetch (the lock held): its fresh key, or None when it is refused
        (a fetch failed lately, or the unknown kids' budget is spent), or True or False, may
        fetch, on the unknown kids' budget (still unspent: the caller spends it only when it
        begins the fetch, never while it waits on another) or off it, or a `_Check`: the token must
        first be tried under the last set's key for its `kid`, which the caller does with the
        lock released, then asks again with `checked`, that key and whether it was accepted.
        A lookup is admitted on arrival and again before it begins any fetch, however long it
        waited for one in flight."""
        now, wait = self._clock(), self._config.jwks_min_refetch_seconds
        recorded = (self._fetched_at, self._failed_at, self._unknown_at)
        if any(t is not None and now < t for t in recorded):
            self._keys, self._named = {}, None
            self._fetched_at = self._failed_at = self._unknown_at = None
        fresh = self._fetched_at is not None and now - self._fetched_at < self._lifetime
        if not fresh:
            self._keys = {}
        if kid in self._keys:
            return self._keys[kid]
        if self._failed_at is not None and now - self._failed_at < wait:
            return None
        # A kid the last set named, its token accepted under that set's key for it (signature
        # and claims), or the first fetch, needs no budget; any other may be a forgery's or
        # a replay's, and spends only the unknown kids' own (an empty set names none). The
        # old key only spares a fetch's budget: the token is verified with the fetched key,
        # never with it.
        named = self._named
        if named is None:
            return False
        if kid in named and checked is not None and checked[0] is not named[kid]:
            checked = None  # tried under a key the set no longer gives this kid
        if kid in named and check and checked is None:
            return _Check(named[kid])
        if kid not in named or (checked is not None and not checked[1]):
            if self._unknown_at is not None and now - self._unknown_at < wait:
                return None
            return True
        return False

    def get(
        self, kid: str, accepted: Callable[[dict[str, Any]], bool] | None = None
    ) -> dict[str, Any] | None:
        """The key for `kid`, or None. `accepted` tells whether the token would be accepted
        under a key, its signature and its claims: a lookup whose token would not be under
        the last set's key for its `kid` (a forgery, or a well-signed token refused for its
        claims, an expired one replayed) spends the unknown kids' budget, as a `kid` that set
        did not name does."""
        with self._lock:
            # The first fetch to begin after this lookup arrived serves it.
            due = self._started + 1
            # The last set's key for `kid` this lookup's token was tried under, and the verdict.
            checked: tuple[dict[str, Any], bool] | None = None
            while True:
                admitted = self._admit(kid, checked, accepted is not None)
                if admitted is None or isinstance(admitted, dict):
                    return admitted
                if isinstance(admitted, _Check):
                    # An untrusted token's signature is never checked under the lock: other
                    # lookups, fresh keys and fetches go on while it is. Then admitted again,
                    # whatever changed meanwhile (a key replaced under the kid is tried anew).
                    candidate = admitted.key
                    self._lock.release()
                    try:
                        verdict = accepted(candidate) if accepted is not None else True
                    finally:
                        self._lock.acquire()
                    checked = (candidate, verdict)
                    if self._done >= due:
                        break  # the fetch it was due began and ended meanwhile: it serves
                    continue
                if self._fetching:
                    self._done_cv.wait()
                    if self._done >= due:
                        break
                    continue
                # Admitted again after every fetch it waited on: a fetch that finished while
                # it waited may have left fresh keys, or failed, and those decide first.
                # The unknown kids' budget is spent as the fetch begins, and its interval
                # runs again from when the fetch ends: waiting spends none of it.
                if admitted:
                    self._unknown_at = self._clock()
                self._started, self._fetching = self._started + 1, True
                due = self._started
                self._refresh(charged=bool(admitted))
                break
            # Fetched after this lookup arrived, the keys serve it even when they may not be
            # reused; a lookup that arrives after the fetch began has them only while they
            # live. Keys serve no lookup past their freshness, cacheable or not, however long
            # that lookup took to resume after the fetch (a freshness of 0: only at once, within
            # a second of the response's arrival, never a lookup resuming later).
            resumed = self._clock()
            if not self._served_at <= resumed < self._served_until:
                return None
            return self._served.get(kid)

    def current(self, kid: str, key: dict[str, Any]) -> bool:
        """Whether `key` is still the set's key for `kid`, now: fresh in the cached set, or
        among the keys the latest finished fetch got while they serve. Asked again once the
        token is verified, so a key a fetch retired (or that aged out) meanwhile, while the
        token was checked without the lock, verifies nothing."""
        with self._lock:
            now = self._clock()
            fetched = self._fetched_at
            fresh = fetched is not None and fetched <= now < fetched + self._lifetime
            if fresh and self._keys.get(kid) == key:
                return True
            if self._served_at <= now < self._served_until:
                return self._served.get(kid) == key
            return False


_ABSENT = object()
"""`_path`'s `absent`: the claim is not in the token at all (a claim present as `null` is)."""

_MALFORMED = object()
"""`_path`'s `malformed`: a field on the claim's path is present but is no object (`org: null`
under `org.id`), so the claim is neither present nor absent."""


def _path(claims: Mapping[str, Any], dotted: str, absent: Any = None, malformed: Any = None) -> Any:
    value: Any = claims
    for part in dotted.split("."):
        if not isinstance(value, Mapping):
            return malformed
        if part not in value:
            return absent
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
        self._keys = KeySet(config, fetch, monotonic, clock)

    @property
    def step_up(self) -> bool:
        """Whether the configuration carries a step-up rule (SY-DEC-042 (4).5)."""
        return self.config.step_up

    def begin(self, redirect_uri: str, state: str, reauth: Reauth | None = None) -> AuthRequest:
        raise NotInteractive("the token-verifying adapter has no browser flow")

    def complete(self, presented: str) -> Assertion:
        config = self.config
        # Bounded before it is copied, stripped or split: a credential of any size is refused
        # at the cost of reading its length (the prefix and surrounding blanks allowed for).
        if not isinstance(presented, str) or len(presented) > signature.MAX_TOKEN_LENGTH + 64:
            raise AuthRefused("malformed", "the credential is not a token of a readable size")
        token = signature.parse(presented.removeprefix("Bearer ").strip())
        alg = token.header.get("alg")
        if not isinstance(alg, str) or alg not in config.algorithms:
            raise AuthRefused("algorithm_not_allowed", "the token's alg is not in the allow-list")
        if "crit" in token.header:
            raise AuthRefused("malformed", "a critical header extension is not understood")
        # Refused by name before any key lookup: a refusal only, never an acceptance.
        issuer = token.claims.get("iss")
        if isinstance(issuer, str) and issuer in config.refused_issuers:
            raise AuthRefused(config.refused_issuers[issuer], "the token's issuer is refused")
        kid = token.header.get("kid")
        # WorkOS's key names are its own on any domain: a token signed by one is WorkOS's.
        if isinstance(kid, str) and _WORKOS_KID.fullmatch(kid.strip()):
            raise AuthRefused("refused_issuer", f"the token's kid is a WorkOS key: {WORKOS}")

        def accepted(candidate: dict[str, Any]) -> bool:
            # Signed by that key *and* acceptable by its claims: an expired, wrong-audience or
            # otherwise refused token, however well signed, is no reason to fetch freely.
            try:
                signature.verify(token, alg, candidate)
                self._assertion(token.claims, issuer)
            except AuthRefused:
                return False
            return True

        key = self._keys.get(kid, accepted) if isinstance(kid, str) else None
        if key is None:
            raise AuthRefused("unknown_kid", "the token's kid is not in the issuer's key set")
        signature.verify(token, alg, key)
        assertion = self._assertion(token.claims, issuer)
        # The key was looked up before the token was checked: a fetch in the meantime may have
        # retired it (or it aged out). Only a key still the set's for its kid vouches.
        if not (isinstance(kid, str) and self._keys.current(kid, key)):
            raise AuthRefused("unknown_kid", "the token's key was retired while it was checked")
        return assertion

    def _amr_factor(self, claims: Mapping[str, Any], provider: str) -> str:
        """Entra's or Google's factor: `amr` a list holding `mfa` (Entra's beside a first-factor
        method of its own), else refused, the reason naming what was seen."""
        amr = claims.get(AMR_CLAIM)
        if amr is None:
            raise AuthRefused("no_second_factor", f"{AMR_CLAIM} is absent")
        if not isinstance(amr, list) or not all(isinstance(m, str) for m in amr):
            raise AuthRefused("no_second_factor", f"{AMR_CLAIM} is not a list of methods")
        if AMR_MFA not in amr:
            raise AuthRefused("no_second_factor", f"{AMR_CLAIM} lacks {AMR_MFA!r}")
        if provider == "entra" and not set(amr) & set(ENTRA_FIRST_FACTORS):
            raise AuthRefused(
                "no_second_factor",
                f"{AMR_CLAIM}: {AMR_MFA!r} without a first-factor method "
                f"({', '.join(ENTRA_FIRST_FACTORS)})",
            )
        return AMR_MFA

    def _generic_amr_factor(self, claims: Mapping[str, Any]) -> str:
        """A generic mapping's `amr` factor: a list of methods naming an accepted value, and
        two factors (`mfa` when the issuer's documentation is named, or methods of two kinds at
        least: `AMR_FACTOR_KINDS`), else refused."""
        amr = claims.get(AMR_CLAIM)
        if amr is None:
            raise AuthRefused("no_second_factor", f"{AMR_CLAIM} is absent")
        if not isinstance(amr, list) or not all(isinstance(m, str) for m in amr):
            raise AuthRefused("no_second_factor", f"{AMR_CLAIM} is not a list of methods")
        kinds = {AMR_FACTOR_KINDS[m] for m in amr if m in AMR_FACTOR_KINDS}
        # `mfa` stands for two factors only when the mapping accepts it and the issuer
        # documents it so: documentation of another value says nothing of `mfa`.
        config = self.config
        documented_mfa = (
            AMR_MFA in amr
            and AMR_MFA in config.second_factor_values
            and bool(config.second_factor_documentation)
        )
        if not documented_mfa and len(kinds) < 2:
            raise AuthRefused(
                "no_second_factor",
                f"{AMR_CLAIM} reports factors of {len(kinds)} kind(s), not two",
            )
        for method in self.config.second_factor_values:
            if method in amr:
                return method
        raise AuthRefused(
            "no_second_factor",
            f"{AMR_CLAIM} holds no accepted value ({', '.join(self.config.second_factor_values)})",
        )

    def _assertion(self, claims: Mapping[str, Any], issuer: Any) -> Assertion:
        """The token's claims checked (its signature already checked, or being checked)."""
        config = self.config
        if issuer != config.issuer:
            raise AuthRefused("wrong_issuer", "the token's issuer is not the configured one")
        # A WorkOS token on a custom domain: refused by the ids WorkOS writes into it.
        workos = _workos_claim(claims)
        if workos is not None:
            raise AuthRefused("refused_issuer", f"the token holds a WorkOS id: {WORKOS}")
        github = _github_claim(claims)
        if github is not None:
            raise AuthRefused("refused_issuer", f"the token holds a GitHub Actions claim: {GITHUB}")
        # A token bound to a key its holder must prove (RFC 7800 `cnf`: DPoP, RFC 9449, or a
        # client certificate, RFC 8705) is no bearer token: this adapter checks no proof of
        # possession, so a copy of one is refused, never taken as its holder's.
        if "cnf" in claims:
            raise AuthRefused(
                "sender_constrained", "the token is bound to a key (cnf) never proved held"
            )
        audience = claims.get("aud")
        firebase_token = config.firebase_project is not None
        # A Firebase ID token's audience is the project id, a string; elsewhere a list may hold it.
        audiences = audience if isinstance(audience, list) and not firebase_token else [audience]
        if config.audience not in audiences:
            raise AuthRefused("wrong_audience", "the token's audience is not the configured one")
        # Every other audience it names must be one we trust (OpenID Connect Core 1.0, 3.1.3.7):
        # a token also issued to a party we do not know is refused, `azp` or not.
        if not all(
            isinstance(entry, str)
            and (entry == config.audience or entry in config.trusted_audiences)
            for entry in audiences
        ):
            raise AuthRefused(
                "wrong_audience", "the token names an audience that is not trusted beside ours"
            )
        # A token for several audiences was issued to the party named in `azp` (OpenID Connect
        # Core 1.0, 3.1.3.7): one issued to another client that merely lists ours is that
        # client's, never ours. Required then; and whenever present, whatever the audiences,
        # it must name ours: a token issued to another party is never ours.
        if len(set(audiences)) > 1 and claims.get("azp") != config.audience:
            raise AuthRefused(
                "wrong_audience", "the token names several audiences and is not authorized for us"
            )
        if "azp" in claims and claims.get("azp") != config.audience:
            raise AuthRefused("wrong_audience", "the token was issued to another party (azp)")
        now, leeway = self._clock(), config.leeway_seconds
        expires = _number(claims, "exp")
        if expires is None:
            raise AuthRefused("missing_claim", "exp")
        if now >= expires + leeway:
            raise AuthRefused("expired", f"expired at {_at(expires).isoformat()}")
        not_before = _number(claims, "nbf")
        issued = _number(claims, "iat")
        # Firebase's sign-in time is required and checked here, whatever the factor's time
        # claim; elsewhere `auth_time` is only checked as that claim.
        signed_in = _number(claims, "auth_time") if firebase_token else None
        if firebase_token:
            for name, value in (("iat", issued), ("auth_time", signed_in)):
                if value is None:
                    raise AuthRefused("missing_claim", name)
        for name, value in (("nbf", not_before), ("iat", issued), ("auth_time", signed_in)):
            if value is not None and value > now + leeway:
                raise AuthRefused("not_yet_valid", f"{name} is in the future")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise AuthRefused("missing_claim", "sub")

        principal_issuer = config.issuer
        if config.tenant_claim:
            # Only the claim's absence is the project-level pool: a tenant present as `null`,
            # as `""` or as any non-string names no tenant, and is refused, never taken for
            # that pool; nor is a path through a field present as no object (`org: null`
            # under `org.id`).
            found = _path(claims, config.tenant_claim, _ABSENT, _MALFORMED)
            tenant = "" if found is _ABSENT else found
            present_but_empty = found is not _ABSENT and found == ""
            if (
                found is _MALFORMED
                or not isinstance(tenant, str)
                or present_but_empty
                or tenant not in config.trusted_tenants
            ):
                shown = "malformed" if found is _MALFORMED else "not a trusted tenant"
                raise AuthRefused("untrusted_tenant", f"{config.tenant_claim}: {shown}")
            if tenant:
                principal_issuer = f"{config.issuer}#{tenant}"

        # The provider's rule holds when the configuration names it, and when the token's own
        # claims do: a generic rule never stands in for it.
        provider = config.amr_provider or _claims_provider(claims)
        method = self._amr_factor(claims, provider) if provider else None
        if provider and not config.amr_provider and config.second_factor_claim != AMR_CLAIM:
            # The deployer's own rule must hold too, beside the provider's.
            method = None
        if method is None and config.second_factor_claim == AMR_CLAIM:
            # RFC 8176: `amr` is a list of methods, whoever's the token. A scalar, or a lone
            # method other than `mfa`, reports one factor, never two.
            method = self._generic_amr_factor(claims)
        if method is None:
            method = _path(claims, config.second_factor_claim)
        if method is None:
            raise AuthRefused("no_second_factor", f"{config.second_factor_claim} is absent")
        if not isinstance(method, str) or method not in config.second_factor_values:
            raise AuthRefused(
                "no_second_factor",
                f"{config.second_factor_claim} is not an accepted value "
                f"({', '.join(config.second_factor_values)})",
            )
        at = (
            _number(claims, config.second_factor_at_claim)
            if config.second_factor_at_claim
            else None
        )
        if at is not None and at > now + leeway:
            raise AuthRefused("not_yet_valid", f"{config.second_factor_at_claim} is in the future")
        # How the factor's time is known: `factor` only under the step-up rule (its acr
        # exactly, auth_time present); else the authentication time alone.
        source: AtSource | None = None
        if at is not None:
            source = "auth_time"
            if config.step_up_acr is not None and claims.get(ACR_CLAIM) == config.step_up_acr:
                source = "factor"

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
                at_source=source,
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
        values: tuple[str, ...] = FIREBASE_SECOND_FACTORS
        if (name := PREFIX + "SECOND_FACTOR_VALUES") in environ:
            # Set, it is the allow-list: set empty (or to commas alone), it names no factor,
            # and is refused rather than read as unset (which would allow both presets').
            values = _list(environ[name])
            if not values:
                raise ConfigError(f"{name} is set but names no second factor")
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
        second_factor_documentation=get("SECOND_FACTOR_DOCUMENTATION"),
        tenant_claim=get("TENANT_CLAIM"),
        trusted_tenants=tenants,
        trusted_audiences=_list(get("TRUSTED_AUDIENCES")),
        step_up_acr=get("STEP_UP_ACR"),
        step_up_policy=get("STEP_UP_POLICY"),
    )


def from_settings(environ: Mapping[str, str] = os.environ) -> TokenVerifyingProvider:
    """The entry point (`sortyard.auth_providers`, name `token`)."""
    return TokenVerifyingProvider(config_from_settings(environ))
