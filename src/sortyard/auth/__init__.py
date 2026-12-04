"""Authentication of people (SY-DEC-028 (1)): the AuthProvider port, the verified Assertion it
returns, and the built-in adapters. Core sees only verified assertions; an adapter refuses
everything else with `AuthRefused(reason)`."""

from sortyard.auth.ports import (
    Assertion,
    AuthProvider,
    AuthRefused,
    AuthRequest,
    Capabilities,
    NotInteractive,
    Principal,
    SecondFactor,
)

__all__ = [
    "Assertion",
    "AuthProvider",
    "AuthRefused",
    "AuthRequest",
    "Capabilities",
    "NotInteractive",
    "Principal",
    "SecondFactor",
]
