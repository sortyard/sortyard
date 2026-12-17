"""Which notification channels a deployment loads (SY-DEC-042 Build entry 1).

Channel adapters are entry points of the group `sortyard.notify_channels`. Several load
together: `SORTYARD_NOTIFY_CHANNELS` names the enabled ones and
`SORTYARD_NOTIFY_DRAINING_CHANNELS` the ones loaded only for content-removal edits ((2).5),
each a comma-separated list of names. Every name is checked before any adapter is constructed,
and a refusal raises `NotifyConfigError` naming it and the group's known names, so the service
refuses to start:

- a name that is not lower-case letters and digits (`fake2`), or whose settings prefix is the
  start of one of the service's own variables (`draining`, `token`, `secrets`, `link`, `port`,
  `interval`; `SERVICE_VARIABLES`): so no channel's
  `SORTYARD_NOTIFY_<NAME>_` prefix is the start of another channel's or the service's own
  variables, and every setting reaches exactly one adapter;
- a name no entry point has, a name listed twice, or a name in both lists;
- an entry point that is not a class, or whose class does not itself implement `send`,
  `receive` and `edit` (a method the class only inherits from the `NotifyChannel` protocol, or
  any protocol, is the protocol's stub, not an implementation; an abstract one is none either),
  or has no static `capabilities` that is a `ChannelCapabilities` value (read from the class
  without running any descriptor or `__getattr__`, before any instance exists).

Each adapter is then constructed as `factory(settings, secret)`, with its
`SORTYARD_NOTIFY_<NAME>_*` variables (the prefix removed) and the secret reader `secret_for(name)`
gives it.
"""

from __future__ import annotations

import inspect
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from sortyard import plugins
from sortyard.notify.ports import ChannelCapabilities, NotifyChannel, SecretReader

GROUP = "sortyard.notify_channels"
ENABLED_ENV = "SORTYARD_NOTIFY_CHANNELS"
DRAINING_ENV = "SORTYARD_NOTIFY_DRAINING_CHANNELS"
TOKEN_FILE_ENV = "SORTYARD_NOTIFY_TOKEN_FILE"
SECRETS_DIR_ENV = "SORTYARD_NOTIFY_SECRETS_DIR"
LINK_ENV = "SORTYARD_NOTIFY_LINK"
PORT_ENV = "SORTYARD_NOTIFY_PORT"
INTERVAL_ENV = "SORTYARD_NOTIFY_INTERVAL_SECONDS"
# The service's own SORTYARD_NOTIFY_ variables (sortyard.services.notify reads these names and
# no other of the prefix): no channel's settings prefix may reach them.
SERVICE_VARIABLES = (
    ENABLED_ENV,
    DRAINING_ENV,
    TOKEN_FILE_ENV,
    SECRETS_DIR_ENV,
    LINK_ENV,
    PORT_ENV,
    INTERVAL_ENV,
    # The deployment's other variables of the prefix, read by the API (sortyard.api.notify,
    # sortyard.auth.stepup) where the same environment may reach the loader.
    "SORTYARD_NOTIFY_BIND_TTL",
    "SORTYARD_NOTIFY_OUTBOX_DRAIN_SECONDS",
    "SORTYARD_NOTIFY_STEP_UP_MAX_AGE",
)
METHODS = ("send", "receive", "edit")
# A channel name: lower-case letters and digits, so no name's settings prefix is another's.
NAME = re.compile(r"[a-z][a-z0-9]*")


class NotifyConfigError(Exception):
    """The configured channels cannot be loaded; the service refuses to start."""


@dataclass(frozen=True)
class Channels:
    """The loaded adapters by name: `enabled` send and answer, `draining` only remove content."""

    enabled: Mapping[str, NotifyChannel] = field(default_factory=dict)
    draining: Mapping[str, NotifyChannel] = field(default_factory=dict)


def _refuse(reason: str, known: Sequence[str]) -> NotifyConfigError:
    return NotifyConfigError(
        f"{reason} (entry point group {GROUP}); known: {', '.join(known) or '(none)'}"
    )


def _prefix(name: str) -> str:
    return f"SORTYARD_NOTIFY_{name.upper()}_"


def _names(environ: Mapping[str, str], variable: str, known: Sequence[str]) -> list[str]:
    names = [name.strip() for name in environ.get(variable, "").split(",") if name.strip()]
    for name in names:
        if not NAME.fullmatch(name):
            raise _refuse(
                f"{variable} names {name!r}, not a channel name (lower-case letters and digits)",
                known,
            )
        reached = [v for v in SERVICE_VARIABLES if v.startswith(_prefix(name))]
        if reached:
            raise _refuse(
                f"{variable} names {name!r}, whose settings prefix {_prefix(name)} would read "
                f"{', '.join(reached)}",
                known,
            )
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise _refuse(f"{variable} names {', '.join(repeated)} more than once", known)
    return names


def settings_for(environ: Mapping[str, str], name: str) -> dict[str, str]:
    """The `SORTYARD_NOTIFY_<NAME>_*` variables, the prefix removed. `name` is a checked
    channel name (letters and digits), so no other channel's variable has this prefix."""
    if not NAME.fullmatch(name):
        raise NotifyConfigError(f"{name!r} is not a channel name (lower-case letters and digits)")
    prefix = _prefix(name)
    return {key[len(prefix) :]: value for key, value in environ.items() if key.startswith(prefix)}


def _is_protocol(owner: type) -> bool:
    return bool(getattr(owner, "_is_protocol", False))


def _implemented(adapter: type, method: str) -> bool:
    """Whether a class of the adapter's own (not a protocol) defines `method` as a callable."""
    for owner in inspect.getmro(adapter):
        if method in vars(owner):
            value = vars(owner)[method]
            if _is_protocol(owner) or getattr(value, "__isabstractmethod__", False):
                return False
            if isinstance(value, staticmethod | classmethod):
                value = value.__func__
            return callable(value)
    return False


def _check(name: str, adapter: object, known: Sequence[str]) -> None:
    """The class an entry point names holds the port, read without making an instance."""
    if not inspect.isclass(adapter):
        raise _refuse(
            f"notify channel {name!r} is a {type(adapter).__name__}, not an adapter class", known
        )
    missing = [method for method in METHODS if not _implemented(adapter, method)]
    if missing:
        raise _refuse(f"notify channel {name!r} has no {', '.join(missing)}", known)
    capabilities = None
    for owner in inspect.getmro(adapter):
        if "capabilities" in vars(owner):
            capabilities = vars(owner)["capabilities"]
            break
    if type(capabilities) is not ChannelCapabilities:
        raise _refuse(
            f"notify channel {name!r} has no static ChannelCapabilities `capabilities` "
            f"(found {type(capabilities).__name__})",
            known,
        )


def load_channels(
    environ: Mapping[str, str] = os.environ,
    secret_for: Callable[[str], SecretReader] | None = None,
) -> Channels:
    """The configured channel adapters, checked and constructed. `secret_for(name)` is the
    secret reader handed to adapter `name`; with none, an adapter reading a secret is refused."""
    known = plugins.names(GROUP)
    enabled = _names(environ, ENABLED_ENV, known)
    draining = _names(environ, DRAINING_ENV, known)
    both = sorted(set(enabled) & set(draining))
    if both:
        raise _refuse(
            f"{', '.join(both)} named in both {ENABLED_ENV} and {DRAINING_ENV}; "
            "a channel is either enabled or draining",
            known,
        )
    names = enabled + draining
    try:
        adapters = plugins.load_all(GROUP, names)
    except plugins.PluginError as missing:
        raise _refuse(f"{missing.name!r} names no notify channel", missing.known) from None
    for name, adapter in zip(names, adapters, strict=True):
        _check(name, adapter, known)
    reader = secret_for or _no_secrets
    built: dict[str, NotifyChannel] = {}
    for name, adapter in zip(names, adapters, strict=True):
        factory: Callable[[Mapping[str, str], SecretReader], NotifyChannel] = adapter  # type: ignore[assignment]
        built[name] = factory(settings_for(environ, name), reader(name))
    return Channels(
        enabled={name: built[name] for name in enabled},
        draining={name: built[name] for name in draining},
    )


def _no_secrets(channel: str) -> SecretReader:
    def secret(name: str) -> bytes:
        raise NotifyConfigError(f"notify channel {channel!r} has no secret reader for {name!r}")

    return secret
