"""Core's own checks on what an adapter answers (SY-DEC-028 (1).3).

A second factor is required whatever the adapter: an adapter that cannot assert one is refused
at start (`require_capable`), and a session is never started from an assertion whose second
factor is not asserted (`accept`), even if the adapter let it through. The one waiver is the
deployer's, in the evidence rule (`accept_without_second_factor`, owner intent I114): an
assertion that says no second factor was asserted (`asserted=False`) and carries the rule's
reason (`waived`) is accepted, and the session records it as such. The capability check has no
waiver.
"""

from __future__ import annotations

import datetime as dt

from sortyard.auth.ports import (
    Assertion,
    AuthConfigError,
    AuthProvider,
    AuthRefused,
    Callback,
    Capabilities,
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


def accept(assertion: Assertion, now: dt.datetime | None = None) -> Assertion:
    """The assertion, if a session may start from it; else `AuthRefused`."""
    if not isinstance(assertion, Assertion):
        raise AuthRefused("invalid_assertion", "the adapter answered no Assertion")
    principal = assertion.principal
    if not principal.issuer or not principal.subject:
        raise AuthRefused("invalid_assertion", "the assertion names no issuer and subject")
    factor = assertion.second_factor
    waived = factor.asserted is False and isinstance(factor.waived, str) and factor.waived.strip()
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
    return accept(provider.complete(response), now)
