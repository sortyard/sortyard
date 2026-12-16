"""The auth provider port: what core sees of an identity provider (SY-DEC-028 (1)).

An adapter verifies everything itself (signature, issuer, audience, expiry, nonce and state)
and answers only a verified `Assertion`, or raises `AuthRefused` with a reason naming what it
saw. Core never handles an unverified token. Adapters are found by entry point
(`sortyard.auth.discovery`); core imports no provider SDK (`tests/test_auth_boundary.py`).

A second factor is required whatever the adapter: `sortyard.auth.session` refuses an assertion
whose `second_factor.asserted` is not true, and refuses an adapter whose `capabilities` say it
cannot assert one. The assertion must be about this sign-in, never an account flag. The one
exception is a deployer's explicit waiver in the evidence rule (owner intent I114): the
assertion then says `asserted=False` with the waiver's reason in `waived`, and the session
records that no second factor was asserted.

Step-up (SY-DEC-042 (4).5): `begin` may be given a `Reauth`, asking the issuer for a fresh
authentication with a second factor no older than `max_age`. The adapter says how it knows when
the factor was presented (`SecondFactor.at_source`): `factor` only when its step-up rule
evidences the factor itself at that time, `auth_time` when only the authentication time was
read, `issued_at` when it fell back to the token's issue time. Only `factor` is step-up
evidence (`sortyard.auth.session.accept_step_up`).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable


class AuthError(Exception):
    """Base of the auth errors. Its text never carries a token or a secret."""


class AuthRefused(AuthError):
    """A sign-in or token was refused. `code` is a short fixed word a caller may branch on;
    `reason` is the human text naming what was seen (never a token)."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


class AuthConfigError(AuthError):
    """The configured adapter cannot be used: unknown, misconfigured, or unable to assert a
    second factor. The service refuses to start on it."""


class AuthNotConfigured(AuthConfigError):
    """The adapter's required settings (its issuer, its client) are not set at all: browser
    sign-in is off and the adapter is never used, rather than the service refusing to start.
    A setting that is present but wrong is an `AuthConfigError`, and the service refuses."""


class NotInteractive(AuthError):
    """`begin` of an adapter with no browser flow (the token-verifying adapter)."""


@dataclass(frozen=True)
class Principal:
    """The external identity: `issuer` and `subject` are the key. The rest are hints only,
    never used to match one principal to another."""

    issuer: str
    subject: str
    display_name: str | None = None
    email: str | None = None
    email_verified: bool | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.issuer, self.subject)


AtSource = Literal["factor", "auth_time", "issued_at"]
AT_SOURCES: tuple[str, ...] = ("factor", "auth_time", "issued_at")


@dataclass(frozen=True)
class Reauth:
    """A step-up re-authentication asked for: a second factor presented no longer than
    `max_age` before the sign-in, and the moment it was asked for (`requested_at`)."""

    max_age: dt.timedelta
    requested_at: dt.datetime


#: How far ahead of our clock a factor's time (the issuer's) may lie and still be step-up
#: evidence: the issuer's and our clocks may differ by this much. A time further ahead is
#: never fresh; the issuer's time is kept as it is, never replaced by ours.
FACTOR_SKEW = dt.timedelta(seconds=60)


@dataclass(frozen=True)
class SecondFactor:
    """Whether a second factor was used for this sign-in, and the evidence: `method` names
    what the provider reported (e.g. `pwd+otp`, `mfa`, an `acr` value), `at` when, `source`
    whether it came from a token claim or a provider API result. `waived` is set only when
    no second factor was evidenced and the deployer's evidence rule accepts the sign-in
    without one (`asserted` is then false): the rule's stated reason, recorded on the session.
    `at_source` says how `at` was known: `factor` (the adapter's step-up rule evidences the
    factor was presented then), `auth_time` (the authentication time only), `issued_at` (the
    token's issue time), or None (unknown)."""

    asserted: bool
    method: str | None
    at: dt.datetime | None
    source: Literal["claim", "api"]
    waived: str | None = None
    at_source: AtSource | None = None


@dataclass(frozen=True)
class Assertion:
    principal: Principal
    second_factor: SecondFactor
    issued_at: dt.datetime
    expires_at: dt.datetime


@dataclass(frozen=True)
class Capabilities:
    """What an adapter can do. `second_factor` false means the adapter cannot assert one, and
    core refuses to start with it."""

    second_factor: bool
    interactive: bool


@dataclass(frozen=True)
class AuthRequest:
    """One browser sign-in begun: `url` is where the browser goes. The caller keeps the whole
    request server side (never in the browser) and hands it back in the `Callback`: it holds
    the PKCE verifier and the nonce, so the adapter itself keeps no state between the two."""

    url: str
    redirect_uri: str
    state: str
    nonce: str
    code_verifier: str
    created_at: dt.datetime


@dataclass(frozen=True)
class Callback:
    """What came back to `redirect_uri`: the `code` and `state` query parameters (or `error`),
    with the `AuthRequest` the caller kept for this sign-in."""

    request: AuthRequest
    state: str
    code: str | None = None
    error: str | None = None
    error_description: str | None = field(default=None, repr=False)


@runtime_checkable
class AuthProvider(Protocol):
    """The port. `begin` starts a browser sign-in (adapters with none raise `NotInteractive`),
    a step-up re-authentication when given `reauth`; `complete` takes the callback of one, or a
    bearer token, and answers a verified `Assertion` or raises `AuthRefused`."""

    @property
    def capabilities(self) -> Capabilities: ...

    def begin(self, redirect_uri: str, state: str, reauth: Reauth | None = None) -> AuthRequest: ...

    def complete(self, response: Callback | str) -> Assertion: ...
