"""Extensible authentication (SY-DEC-028 (1)): the `AuthProvider` port and its types
(`ports`), adapter discovery and selection (`discovery`), core's second-factor checks
(`session`), the per-issuer evidence rules (`evidence`), the generic OIDC adapter (`oidc`) and a
strict fake adapter for tests (`fake`). Core imports no provider SDK
(`tests/test_auth_boundary.py`)."""

from sortyard.auth.discovery import open_provider, resolve
from sortyard.auth.ports import (
    Assertion,
    AuthConfigError,
    AuthError,
    AuthNotConfigured,
    AuthProvider,
    AuthRefused,
    AuthRequest,
    Callback,
    Capabilities,
    NotInteractive,
    Principal,
    Reauth,
    SecondFactor,
)
from sortyard.auth.session import accept, accept_step_up, require_capable, sign_in

__all__ = [
    "Assertion",
    "AuthConfigError",
    "AuthError",
    "AuthNotConfigured",
    "AuthProvider",
    "AuthRefused",
    "AuthRequest",
    "Callback",
    "Capabilities",
    "NotInteractive",
    "Principal",
    "Reauth",
    "SecondFactor",
    "accept",
    "accept_step_up",
    "open_provider",
    "require_capable",
    "resolve",
    "sign_in",
]
