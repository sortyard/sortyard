"""What the subscription sign-in operations reach outside the database (owner intents I96, I106).

`Credentials` is handed to the API service at start: the credential store the sign-ins write
into (`sortyard.secrets`) and the Codex issuer's device-code grant. The HTTP issuer is
`sortyard.services.codex_auth.HttpCodexIssuer`; tests use a strict fake of the same three
endpoints. Nothing here carries a token back to a caller: `exchange` returns the provider's
tokens to the handler, which writes them to the store and answers without them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from sortyard.secrets import CredentialStore


class CodexError(Exception):
    """The issuer refused or failed. `transient` is true when trying again may succeed (no
    answer, a 5xx, a 429): a poll then stays pending. The text never carries a token."""

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


class DeviceCodeOff(CodexError):
    """The issuer answered 404 to a device-code request: device-code login is off for the
    account (ChatGPT, Settings, Security, "Allow device code login")."""


@dataclass(frozen=True)
class DeviceCode:
    device_auth_id: str
    user_code: str
    interval_seconds: int


@dataclass(frozen=True)
class Grant:
    """The person approved the device code: what the token exchange takes."""

    authorization_code: str
    code_verifier: str


class CodexIssuer(Protocol):
    #: Where the person enters the user code.
    verification_url: str

    def user_code(self) -> DeviceCode:
        """Start a device-code grant; DeviceCodeOff when the account has it turned off."""

    def poll(self, device_auth_id: str, user_code: str) -> Grant | None:
        """The grant once approved; None while it is still pending."""

    def exchange(self, grant: Grant) -> dict[str, Any]:
        """The provider's tokens for an approved grant (`id_token`, `access_token`,
        `refresh_token`)."""


class ClaudeChannel(Protocol):
    """The API's side of the channel Secret to the Claude sign-in Job (one flow at a time).
    It reads the channel's metadata only and writes the person's code without reading it."""

    def request(self, flow: str, name: str) -> None:
        """Ask the kernel service for a sign-in Job for `flow`, writing credential `name`."""

    def notes(self) -> dict[str, str]:
        """What the Job reported: `flow`, `state`, `authorize-url`, `reason`."""

    def send_code(self, flow: str, code: str) -> None:
        """Hand the person's code to the Job of `flow`."""

    def cancel(self, flow: str) -> None:
        """Ask the kernel service to stop the Job of `flow`."""


@dataclass(frozen=True)
class Credentials:
    store: CredentialStore
    codex: CodexIssuer
    #: The one workspace the installation's credentials belong to (kernel.credentialWorkspace,
    #: SORTYARD_CREDENTIAL_WORKSPACE). None: they belong to none, and the operations answer 503.
    workspace: str | None = None
    #: None when no sign-in image is configured (kernel.signIn.image): Claude sign-in is off.
    claude: ClaudeChannel | None = None
