"""Second-factor evidence rules, per issuer (SY-DEC-028 (1).4).

The deployer must configure one rule; there is no default that accepts anything. A rule reads
the verified claims of this sign-in's token and answers a `SecondFactor`, or refuses with a
reason naming what it saw:

- `amr_mfa` (a): `amr` contains `mfa` (RFC 8176), for an issuer documented to emit it only for
  a multi-factor sign-in; the rule records that documentation (`source`).
- `amr_factor_kinds` (b): `amr` lists methods of at least two distinct factor kinds
  (knowledge, possession, inherence). One method alone, or two of one kind (`hwk`+`swk`), is
  one factor.
- `acr` (c): `acr` exactly equal to an allow-listed value (OIDC defines no order of `acr`
  values, so there is no "at or above"), with the documentation (`source`) that the value is
  emitted solely after a multi-factor sign-in for this request.
- `claim` (d): a named issuer-specific claim (a dotted path, e.g.
  `firebase.sign_in_second_factor`) with its accepted values listed. An ordinary identity or
  token claim (`IDENTITY_CLAIMS`: the registered JWT claims, OIDC's ID-token and standard
  claims, `email_verified` among them, and WorkOS's user and profile fields) is refused at
  configuration, as any segment of the path and in any letter case: it says who signed in or
  what the token is, never that a second factor was presented, whatever the issuer (a WorkOS
  issuer the adapter cannot recognise by its URL or discovery document included).

A named provider's refusal conditions hold under every rule (`provider`), checked before the
rule itself, so no rule (`claim`, `acr`, `amr_factor_kinds`) accepts what the provider's table
row refuses (SY-DEC-028 (1).4, (1).5):

- `entra`: `amr` missing, `amr` without `mfa`, or `mfa` with no first-factor method of its own
  (the Temporary Access Pass shape: Entra emits `mfa` alone, or `otp` and `mfa`, for a pass, so
  `otp` is not an Entra first factor) are refused.
- `google`: `amr` missing, or present without `mfa`, is refused.
- `workos`: every token is refused, with the missing-evidence reason. WorkOS documents no
  `amr`/`acr` in Connect ID tokens and no MFA claim at all, so no claim it carries (an
  ordinary identity claim named in a `claim` rule included) is evidence of a second factor.
  A token carrying WorkOS's own ids (`sub`, `sid` or `org_id` a WorkOS object id) is refused
  so under every provider label: a WorkOS issuer behind a custom domain is still WorkOS.

A rule may also carry `accept_without_second_factor`: the deployer's stated reason (owner intent
I114: Google sends `amr` only once the app's brand is verified) for accepting a sign-in whose
token evidences no second factor. Off unless set; the default stays strict. With it, a token the
rule (or the provider's refusals) would refuse as `second_factor_missing` or
`second_factor_insufficient` answers `SecondFactor(asserted=False, waived=<reason>)` instead,
never a second factor; a token that does evidence one is still recorded as asserted. The
waiver covers evidence that is absent or short, not a token a provider refusal names as
untrustworthy: the WorkOS refusal and Entra's Temporary Access Pass shape still refuse, as does
a malformed `amr`. Every other check (signature, issuer, audience, nonce, membership) is
unchanged.

A rule may also carry a step-up rule (`step_up`, SY-DEC-042 (4).5): an `acr` value the
deployer has configured the issuer to emit only when a second factor is presented in that very
authentication, with the issuer policy it relies on named (`policy`, an https reference).
Without its policy it is refused at configuration, and so it is for the named providers
`entra`, `google` and `workos` (their rows offer no step-up rule in this slice). The answered
`SecondFactor.at_source` is `factor` only when a step-up rule is configured, the token's `acr`
is exactly its value, `auth_time` is present and the rule's factor evidence is asserted;
`auth_time` when only the authentication time was read; `issued_at` when `auth_time` was absent
and the time fell back to `iat`. Only `factor` is step-up evidence.

A generic rule never overrides a provider-specific refusal. The label is not the deployer's
choice for these issuers: the OIDC adapter refuses an Entra, Google or WorkOS issuer whose rule
names another provider, whether its host shows it (`sortyard.auth.oidc.issuer_profile`) or
its discovery document does (`sortyard.auth.oidc.document_profiles`: a custom domain whose
endpoints are the provider's, or whose document carries Entra's own members).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from sortyard.auth.ports import AtSource, AuthConfigError, AuthRefused, SecondFactor

KINDS = ("amr_mfa", "amr_factor_kinds", "acr", "claim")
PROVIDERS = ("entra", "google", "workos", "okta", "keycloak", "generic")

# RFC 8176 methods by factor kind. Methods not listed (`mfa`, `mca`, `geo`, `rba`, `user`,
# `wia`) are of no kind: they never count towards the two kinds of rule (b).
FACTOR_KINDS: dict[str, str] = {
    "pwd": "knowledge",
    "pin": "knowledge",
    "kba": "knowledge",
    "otp": "possession",
    "hwk": "possession",
    "swk": "possession",
    "sms": "possession",
    "tel": "possession",
    "sc": "possession",
    "pop": "possession",
    "fpt": "inherence",
    "face": "inherence",
    "iris": "inherence",
    "retina": "inherence",
    "vbm": "inherence",
}
# A first-factor method of its own (Entra: what `mfa` must stand beside). Not `otp`: Entra
# emits `otp` with `mfa` for a Temporary Access Pass, one factor presented as two.
ENTRA_FIRST_FACTOR = frozenset(FACTOR_KINDS) - {"otp"}
# Providers whose table row makes `amr` with `mfa` mandatory, whatever the rule.
AMR_MFA_REQUIRED = frozenset({"entra", "google"})

# Claims of every OIDC issuer that say who signed in or what the token is: never a `claim`
# rule's evidence (RFC 7519 4.1, OIDC Core 2 and 5.1, RFC 8176 aside: amr and acr have rules of
# their own). Checked on the first segment of the rule's dotted path.
IDENTITY_CLAIMS = frozenset(
    {
        "iss", "sub", "aud", "exp", "nbf", "iat", "jti",
        "auth_time", "nonce", "azp", "at_hash", "c_hash", "s_hash", "sid", "amr", "acr",
        "name", "given_name", "family_name", "middle_name", "nickname",
        "preferred_username", "profile", "picture", "website", "email", "email_verified",
        "gender", "birthdate", "zoneinfo", "locale", "phone_number",
        "phone_number_verified", "address", "updated_at",
        # Registered token claims (RFC 8693 4, RFC 7800 3.1, RFC 9068 2.2): who acts, what
        # the token may do and for whom; none says a second factor was presented.
        "act", "may_act", "scope", "client_id", "cnf", "typ",
        # WorkOS's own token claims (organisation, roles, entitlements): a WorkOS issuer
        # behind a custom domain the adapter cannot recognise still has none of them taken
        # as evidence.
        "org_id", "role", "roles", "permissions", "entitlements", "feature_flags",
        # WorkOS's user and profile fields, and the upstream IdP's attributes it relays: who
        # signed in, as WorkOS or the IdP behind it says, never a factor WorkOS verified.
        "first_name", "last_name", "profile_picture_url", "organization_id", "external_id",
        "metadata", "connection_id", "connection_type", "idp_id", "raw_attributes",
        "custom_attributes", "impersonator", "session_id",
    }
)  # fmt: skip
# WorkOS object ids: a prefix and a ULID. A token whose `sub`, `sid` or `org_id` is one is a
# WorkOS token, whatever the issuer's URL or the rule's provider label (a custom domain in
# front of WorkOS whose discovery document names only that domain included).
_WORKOS_ID = re.compile(r"(?:user|session|org)_[0-9A-HJKMNP-TV-Z]{26}")
_WORKOS_ID_CLAIMS = ("sub", "sid", "org_id")

# Providers whose table row offers no step-up rule in this slice.
NO_STEP_UP = frozenset({"entra", "google", "workos"})

MISSING = "second_factor_missing"
INSUFFICIENT = "second_factor_insufficient"


@dataclass(frozen=True)
class EvidenceRule:
    kind: str
    provider: str = "generic"
    source: str | None = None
    values: tuple[str, ...] = ()
    claim: str | None = None
    without_second_factor: str | None = None
    # The step-up rule: the `acr` the issuer emits only when a second factor is presented in
    # that authentication, and the issuer policy (an https reference) it relies on.
    step_up_acr: str | None = None
    step_up_policy: str | None = None

    def __post_init__(self) -> None:
        self._check_step_up()
        if self.without_second_factor is not None and not self.without_second_factor.strip():
            raise AuthConfigError(
                "evidence rule accept_without_second_factor must state the reason the "
                "second factor is waived"
            )
        if self.kind not in KINDS:
            raise AuthConfigError(
                f"second-factor evidence rule {self.kind!r} is unknown; one of {', '.join(KINDS)}"
            )
        if self.provider not in PROVIDERS:
            raise AuthConfigError(
                f"evidence rule provider {self.provider!r} is unknown; "
                f"one of {', '.join(PROVIDERS)}"
            )
        if self.kind in ("amr_mfa", "acr") and not (self.source or "").strip():
            raise AuthConfigError(
                f"evidence rule {self.kind} must record the issuer documentation (source) "
                "showing the value is emitted only after a multi-factor sign-in"
            )
        if self.kind in ("acr", "claim") and not self.values:
            raise AuthConfigError(f"evidence rule {self.kind} needs its accepted values listed")
        if self.kind == "claim" and not (self.claim or "").strip():
            raise AuthConfigError("evidence rule claim needs the claim it reads named")
        if self.kind == "claim" and any(
            part.strip().lower() in IDENTITY_CLAIMS for part in (self.claim or "").split(".")
        ):
            raise AuthConfigError(
                f"evidence rule claim {self.claim!r} is an ordinary identity or token claim, "
                "not evidence of a second factor; name the issuer's own second-factor claim, "
                "or use amr_mfa, amr_factor_kinds or acr"
            )
        if self.kind == "acr" and self.provider == "entra":
            # Entra: `acrs` and `acr` are never evidence by themselves, only beside `amr`.
            raise AuthConfigError("for entra, acr is not evidence on its own; use amr_mfa")

    def _check_step_up(self) -> None:
        if self.step_up_acr is None and self.step_up_policy is None:
            return
        if not isinstance(self.step_up_acr, str) or not self.step_up_acr.strip():
            raise AuthConfigError(
                "evidence rule step_up needs its acr: the value the issuer emits only when a "
                "second factor is presented in that authentication"
            )
        if not policy_reference(self.step_up_policy):
            raise AuthConfigError(
                "evidence rule step_up must name the issuer policy it relies on (policy, an "
                "https reference): without it nothing says the acr is emitted only when a "
                "second factor is presented"
            )
        if self.provider in NO_STEP_UP:
            raise AuthConfigError(
                f"evidence rule step_up is not offered for provider {self.provider!r}: its "
                "table row offers no step-up rule yet (SY-DEC-042 (4).5)"
            )

    @property
    def step_up(self) -> bool:
        """Whether a step-up rule is configured."""
        return self.step_up_acr is not None

    @classmethod
    def parse(cls, text: str | Mapping[str, Any] | None) -> EvidenceRule:
        """A rule from its configuration (JSON text or a mapping); none configured refuses."""
        if text is None or (isinstance(text, str) and not text.strip()):
            raise AuthConfigError(
                "no second-factor evidence rule is configured for the issuer; there is no "
                "default rule (SY-DEC-028 (1).4)"
            )
        try:
            raw = json.loads(text) if isinstance(text, str) else dict(text)
        except json.JSONDecodeError as error:
            raise AuthConfigError(f"second-factor evidence rule is not JSON: {error}") from None
        if not isinstance(raw, dict):
            raise AuthConfigError("second-factor evidence rule must be a JSON object")
        unknown = set(raw) - {
            "rule",
            "provider",
            "source",
            "values",
            "claim",
            "accept_without_second_factor",
            "step_up",
        }
        if unknown:
            raise AuthConfigError(f"evidence rule has unknown keys: {', '.join(sorted(unknown))}")
        values = raw.get("values") or []
        if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
            raise AuthConfigError("evidence rule values must be a list of non-empty strings")
        waiver = raw.get("accept_without_second_factor")
        if waiver is not None and not isinstance(waiver, str):
            raise AuthConfigError(
                "evidence rule accept_without_second_factor must be a string: the reason"
            )
        step_up = raw.get("step_up")
        if step_up is not None and (
            not isinstance(step_up, dict)
            or set(step_up) - {"acr", "policy"}
            or not all(isinstance(v, str) for v in step_up.values())
        ):
            raise AuthConfigError(
                "evidence rule step_up must be an object with acr and policy (strings)"
            )
        return cls(
            step_up_acr=step_up.get("acr", "") if step_up is not None else None,
            step_up_policy=step_up.get("policy") if step_up is not None else None,
            without_second_factor=waiver,
            kind=str(raw.get("rule") or ""),
            provider=str(raw.get("provider") or "generic"),
            source=raw.get("source"),
            values=tuple(values),
            claim=raw.get("claim"),
        )

    def _workos_refusal(self, claims: Mapping[str, Any]) -> None:
        """WorkOS: every token refused, before any of its claims is read, whether the rule
        names WorkOS or the token carries WorkOS's own ids."""
        if self.provider == "workos" or _workos_token(claims):
            raise AuthRefused(
                MISSING,
                _missing(claims, "second-factor")
                + ": WorkOS documents no amr, acr or MFA claim in its tokens, so no claim it "
                "carries is trusted as evidence (SY-DEC-028 (1).5); broker the upstream IdP "
                "directly as its own issuer, or use an adapter that verifies the factor",
            )

    def _provider_refusals(self, claims: Mapping[str, Any], amr: list[str] | None) -> None:
        """The named provider's refusal conditions, which hold under every rule."""
        if self.provider not in AMR_MFA_REQUIRED:
            return
        if amr is None:
            raise AuthRefused(MISSING, _missing(claims, "amr"))
        if "mfa" not in amr:
            raise AuthRefused(
                INSUFFICIENT,
                f"amr {_methods(amr)} does not contain mfa, which {self.provider} requires",
            )
        self._pass_refusal(amr)

    def _pass_refusal(self, amr: list[str] | None) -> None:
        """Entra: `mfa` with no first-factor method of its own (the Temporary Access Pass)."""
        if (
            self.provider == "entra"
            and amr is not None
            and "mfa" in amr
            and not ENTRA_FIRST_FACTOR & set(amr)
        ):
            raise AuthRefused(
                INSUFFICIENT,
                f"amr {_methods(amr)} has mfa with no first-factor method of its own "
                "(the Temporary Access Pass shape): one factor presented as two",
            )

    def evaluate(self, claims: Mapping[str, Any]) -> SecondFactor:
        """The second factor this sign-in's verified claims assert, or `AuthRefused`; with
        the deployer's waiver, no second factor (`asserted=False`, `waived`) instead of a
        missing or insufficient refusal. The refusals of a token that is not to be trusted
        (WorkOS, the Temporary Access Pass shape, a malformed `amr`) are never waived."""
        self._workos_refusal(claims)
        self._pass_refusal(_amr(claims))
        try:
            factor = self._evaluate(claims)
        except AuthRefused as refused:
            if self.without_second_factor is None or refused.code not in (MISSING, INSUFFICIENT):
                raise
            return SecondFactor(
                False,
                None,
                _auth_time(claims),
                "claim",
                waived=self.without_second_factor,
            )
        return replace(factor, at_source=self.at_source(claims, factor))

    def at_source(self, claims: Mapping[str, Any], factor: SecondFactor) -> AtSource | None:
        """How the factor's time was known: `factor` only under the step-up rule's conditions
        (its acr exactly, `auth_time` present, the factor evidence asserted)."""
        if (
            self.step_up_acr is not None
            and step_up_offered(self.provider, claims)
            and factor.asserted is True
            and claims.get("acr") == self.step_up_acr
            and _number(claims.get("auth_time")) is not None
        ):
            return "factor"
        return at_source(claims)

    def _evaluate(self, claims: Mapping[str, Any]) -> SecondFactor:
        self._workos_refusal(claims)
        amr = _amr(claims)
        acr = claims.get("acr")
        at = _auth_time(claims)
        self._provider_refusals(claims, amr)
        if self.kind == "amr_mfa":
            if amr is None:
                raise AuthRefused(MISSING, _missing(claims, "amr"))
            if "mfa" not in amr:
                raise AuthRefused(INSUFFICIENT, f"amr {_methods(amr)} does not contain mfa")
            return SecondFactor(True, "+".join(amr), at, "claim")
        if self.kind == "amr_factor_kinds":
            if amr is None:
                raise AuthRefused(MISSING, _missing(claims, "amr"))
            kinds = {FACTOR_KINDS[m] for m in amr if m in FACTOR_KINDS}
            if len(kinds) < 2:
                raise AuthRefused(
                    INSUFFICIENT,
                    f"amr {_methods(amr)} names {len(kinds)} factor kind(s) "
                    f"({', '.join(sorted(kinds)) or 'none'}); two distinct kinds are required",
                )
            return SecondFactor(True, "+".join(amr), at, "claim")
        if self.kind == "acr":
            if acr is None:
                raise AuthRefused(MISSING, _missing(claims, "acr"))
            if not isinstance(acr, str) or acr not in self.values:
                raise AuthRefused(
                    INSUFFICIENT, f"the token's acr is not in the allow-list {list(self.values)}"
                )
            return SecondFactor(True, acr, at, "claim")
        # kind == "claim"
        assert self.claim is not None
        seen = _dotted(claims, self.claim)
        if seen is None:
            raise AuthRefused(MISSING, _missing(claims, self.claim))
        if not isinstance(seen, str) or seen not in self.values:
            raise AuthRefused(
                INSUFFICIENT,
                f"the token's {self.claim} is not an accepted value {list(self.values)}",
            )
        return SecondFactor(True, seen, at, "claim")


# Every RFC 8176 method name: the only `amr` values a refusal repeats.
REGISTERED_METHODS = frozenset(FACTOR_KINDS) | {"mfa", "mca", "geo", "rba", "user", "wia"}


def _methods(amr: list[str]) -> str:
    """A rejected `amr` as a refusal may repeat it: its registered method names, and only the
    count of any others (a signed claim may echo a submitted credential)."""
    named = [m for m in amr if m in REGISTERED_METHODS]
    others = len(amr) - len(named)
    return f"{named}" + (f" (and {others} unregistered method(s))" if others else "")


def _workos_token(claims: Mapping[str, Any]) -> bool:
    return any(
        isinstance(claims.get(name), str) and _WORKOS_ID.fullmatch(claims[name])
        for name in _WORKOS_ID_CLAIMS
    )


def _amr(claims: Mapping[str, Any]) -> list[str] | None:
    amr = claims.get("amr")
    if amr is None:
        return None
    if not isinstance(amr, list) or not all(isinstance(m, str) for m in amr):
        raise AuthRefused(INSUFFICIENT, "amr is not a list of method strings")
    return list(amr)


_HOST_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")
# A `%` not starting a percent escape of two hex digits (`%GG`, `%4`, a trailing `%`).
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def policy_reference(value: Any) -> bool:
    """Whether `value` is an https reference naming a host (an issuer policy, a document): a
    DNS name of two labels or more, no user info, a readable port, no space anywhere and no
    invalid percent escape (`%GG`).
    `https://`, `https:///docs`, `https://x y/`, `https://host:port/` or `https://[x/` name
    none, and are answered False (never a raw error)."""
    if not isinstance(value, str) or not value or not value.isprintable():
        return False
    if any(c.isspace() for c in value) or _BAD_ESCAPE.search(value):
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


# A token's own claims naming a provider with no step-up row: an Entra tenant id, a Google
# client id, a WorkOS identifier.
_GUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
_GOOGLE_CLIENT_SUFFIX = ".apps.googleusercontent.com"


def claims_provider(claims: Mapping[str, Any]) -> str | None:
    """`entra`, `google` or `workos` when the token's own claims say whose it is."""
    tid = claims.get("tid")
    if isinstance(tid, str) and _GUID.fullmatch(tid.strip()):
        return "entra"
    for name in ("azp", "aud"):
        value = claims.get(name)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and item.strip().lower().endswith(_GOOGLE_CLIENT_SUFFIX):
                return "google"
    if _workos_token(claims):
        return "workos"
    return None


def step_up_offered(provider: str | None, claims: Mapping[str, Any]) -> bool:
    """Whether a step-up rule may evidence a factor for this token: neither the configured
    provider nor the one its own claims name is one whose row offers no step-up rule."""
    return provider not in NO_STEP_UP and claims_provider(claims) not in NO_STEP_UP


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def at_source(claims: Mapping[str, Any]) -> AtSource | None:
    """`auth_time` when the authentication time was read, `issued_at` when `_auth_time` falls
    back to `iat`, None when neither is there."""
    if _number(claims.get("auth_time")) is not None:
        return "auth_time"
    if "auth_time" not in claims and _number(claims.get("iat")) is not None:
        return "issued_at"
    return None


def _auth_time(claims: Mapping[str, Any]) -> dt.datetime | None:
    value = claims.get("auth_time", claims.get("iat"))
    if isinstance(value, int | float) and not isinstance(value, bool):
        return timestamp(value, "auth_time")
    return None


def timestamp(value: float, name: str) -> dt.datetime:
    """A token's NumericDate as a UTC time; non-finite or out of range is `AuthRefused`."""
    try:
        if not math.isfinite(value):
            raise ValueError(name)
        return dt.datetime.fromtimestamp(value, dt.UTC)
    except (OverflowError, ValueError, OSError):
        raise AuthRefused("invalid_token", f"the token's {name} is not a usable time") from None


def _dotted(claims: Mapping[str, Any], path: str) -> Any:
    here: Any = claims
    for part in path.split("."):
        if not isinstance(here, Mapping) or part not in here:
            return None
        here = here[part]
    return here


def _missing(claims: Mapping[str, Any], wanted: str) -> str:
    seen = [name for name in ("amr", "acr") if name in claims]
    return (
        f"the token carries no {wanted} claim, so no second factor is evidenced for this "
        f"sign-in (second-factor claims seen: {', '.join(seen) or 'none'})"
    )
