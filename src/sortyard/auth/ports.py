"""The auth provider port (SY-DEC-028 (1).2): all a core caller sees of an adapter.

An adapter verifies what it is given (signature, issuer, audience, expiry, and for a browser
flow nonce and state) and answers only a verified `Assertion`, or raises `AuthRefused` with a
reason. A second factor is required whatever the adapter: an assertion whose
`second_factor.asserted` is not true opens no session.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol


class AuthRefused(Exception):
    """A sign-in or token was refused. `reason` is a short fixed code (as `wrong_issuer`);
    `detail` says what was seen, never a token or a secret."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class NotInteractive(Exception):
    """`begin` of an adapter with no browser flow (the token-verifying adapter)."""


@dataclass(frozen=True)
class Principal:
    """The principal's external identity: (issuer, subject) is the key. The other fields are
    hints only, never keys."""

    issuer: str
    subject: str
    display_name: str | None = None
    email: str | None = None
    email_verified: bool | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.issuer, self.subject)


@dataclass(frozen=True)
class SecondFactor:
    """Whether a second factor was used for *this* sign-in, and what reported it."""

    asserted: bool
    method: str | None = None
    at: datetime | None = None
    source: Literal["claim", "api"] = "claim"


@dataclass(frozen=True)
class Assertion:
    principal: Principal
    second_factor: SecondFactor
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class AuthRequest:
    """Where to send the browser to sign in, for an adapter with a browser flow."""

    url: str
    state: str


@dataclass(frozen=True)
class Capabilities:
    interactive: bool
    second_factor: bool


class AuthProvider(Protocol):
    capabilities: Capabilities

    def begin(self, redirect_uri: str, state: str) -> AuthRequest:
        """Start a browser sign-in; raises `NotInteractive` for an adapter with none."""

    def complete(self, presented: str) -> Assertion:
        """A callback (browser flow) or a bearer token, verified; raises `AuthRefused`."""
