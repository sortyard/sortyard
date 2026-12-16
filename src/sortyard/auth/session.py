"""Core's own checks on what an adapter answers (SY-DEC-028 (1).3).

A second factor is required whatever the adapter: an adapter that cannot assert one is refused
at start (`require_capable`), and a session is never started from an assertion whose second
factor is not asserted (`accept`), even if the adapter let it through. The one waiver is the
deployer's, in the evidence rule (`accept_without_second_factor`, owner intent I114): an
assertion that says no second factor was asserted (`asserted=False`) is accepted only when the
caller passes the configured adapter's waiver (`waiver_of`) and the assertion carries that same
reason (`waived`); the session records it as such. An adapter cannot waive the factor by itself,
and a caller that passes no waiver (an invite's redemption) stays strict. The capability check
has no waiver.

Step-up (SY-DEC-042 (4).5): `accept_step_up` accepts an assertion as evidence of a fresh second
factor only when the factor is asserted, was presented at or after the re-authentication was
asked for, and the adapter knew that time from the factor itself (`at_source` `factor`).
"""

from __future__ import annotations

import datetime as dt

from sortyard.auth.evidence import EvidenceRule
from sortyard.auth.ports import (
    FACTOR_SKEW,
    Assertion,
    AuthConfigError,
    AuthProvider,
    AuthRefused,
    Callback,
    Capabilities,
    Reauth,
)


def require_capable(provider: AuthProvider) -> AuthProvider:
    """The adapter, if it declares it can assert a second factor; else `AuthConfigError`."""
    capabilities = getattr(provider, "capabilities", None)
    if not isinstance(capabilities, Capabilities):
        raise AuthConfigError(
            f"auth provider {type(provider).__name__} declares no capabilities; it must "
            "declare that it can assert a second factor"
        )
    if capabilities.second_factor is not True:
        raise AuthConfigError(
            f"auth provider {type(provider).__name__} cannot assert a second factor; a second "
            "factor is required whatever the adapter (SY-DEC-028 (1).3)"
        )
    return provider


def waiver_of(provider: AuthProvider) -> str | None:
    """The deployer's waiver of the second factor in the adapter's evidence rule, or None."""
    rule = getattr(provider, "evidence", None)
    return rule.without_second_factor if isinstance(rule, EvidenceRule) else None


def accept(
    assertion: Assertion, now: dt.datetime | None = None, waiver: str | None = None
) -> Assertion:
    """The assertion, if a session may start from it; else `AuthRefused`. With `waiver` (the
    configured adapter's, `waiver_of`), an assertion of no second factor carrying that reason
    is accepted too."""
    if not isinstance(assertion, Assertion):
        raise AuthRefused("invalid_assertion", "the adapter answered no Assertion")
    principal = assertion.principal
    if not principal.issuer or not principal.subject:
        raise AuthRefused("invalid_assertion", "the assertion names no issuer and subject")
    factor = assertion.second_factor
    waived = (
        factor.asserted is False
        and isinstance(waiver, str)
        and bool(waiver.strip())
        and factor.waived == waiver
    )
    if factor.asserted is not True and not waived:
        raise AuthRefused(
            "second_factor_missing",
            f"no second factor is asserted for this sign-in (method seen: {factor.method!r})",
        )
    moment = now or dt.datetime.now(dt.UTC)
    if assertion.expires_at <= moment:
        raise AuthRefused("expired", "the assertion has expired")
    return assertion


def sign_in(
    provider: AuthProvider, response: Callback | str, now: dt.datetime | None = None
) -> Assertion:
    """Complete a sign-in through `provider` and keep it only if core accepts it."""
    require_capable(provider)
    return accept(provider.complete(response), now, waiver_of(provider))


def accept_step_up(
    assertion: Assertion, reauth: Reauth, now: dt.datetime | None = None
) -> Assertion:
    """The assertion, if it evidences a second factor presented for this step-up (asserted,
    presented at or after `reauth.requested_at`, its time known from the factor itself, and
    fresh at `now`: no older than `reauth.max_age` and no further ahead than `FACTOR_SKEW`);
    else `AuthRefused` `step_up_refused`."""
    factor = assertion.second_factor
    if factor.asserted is not True:
        raise AuthRefused("step_up_refused", "no second factor is asserted for this sign-in")
    if factor.at_source != "factor":
        raise AuthRefused(
            "step_up_refused",
            f"the factor's time is not known from the factor itself (from {factor.at_source!r})",
        )
    # Compared with the request's actual moment: a token's whole-second time in the same
    # second as the request may predate it, so it is not taken as at or after it.
    if factor.at is None or factor.at < reauth.requested_at:
        raise AuthRefused(
            "step_up_refused", "the second factor was presented before the step-up was asked"
        )
    moment = now or dt.datetime.now(dt.UTC)
    if factor.at > moment + FACTOR_SKEW:
        raise AuthRefused("step_up_refused", "the second factor's time lies in the future")
    if moment - factor.at > reauth.max_age:
        raise AuthRefused("step_up_refused", "the second factor is older than the step-up age")
    return assertion
