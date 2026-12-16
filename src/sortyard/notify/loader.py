"""Which notification channels a deployment loads (SY-DEC-042 Build entry 1).

Channel adapters are entry points of the group `sortyard.notify_channels`. Several load
together: `SORTYARD_NOTIFY_CHANNELS` names the enabled ones and
`SORTYARD_NOTIFY_DRAINING_CHANNELS` the ones loaded only for content-removal edits ((2).5),
each a comma-separated list of names. Every name is checked before any adapter is constructed:
a name no entry point has, a name in both lists, or an adapter class without `send`, `receive`
and `edit` or without a static `ChannelCapabilities` `capabilities` (read from the class, before
any instance exists) raises `NotifyConfigError`, and the service refuses to start. Each adapter
is then constructed as `factory(settings, secret)`, with its `SORTYARD_NOTIFY_<NAME>_*`
variables (the prefix removed) and the secret reader `secret_for(name)` gives it.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from sortyard import plugins
from sortyard.notify.ports import ChannelCapabilities, NotifyChannel, SecretReader

GROUP = "sortyard.notify_channels"
ENABLED_ENV = "SORTYARD_NOTIFY_CHANNELS"
DRAINING_ENV = "SORTYARD_NOTIFY_DRAINING_CHANNELS"
METHODS = ("send", "receive", "edit")


class NotifyConfigError(Exception):
    """The configured channels cannot be loaded; the service refuses to start."""


@dataclass(frozen=True)
class Channels:
    """The loaded adapters by name: `enabled` send and answer, `draining` only remove content."""

    enabled: Mapping[str, NotifyChannel] = field(default_factory=dict)
    draining: Mapping[str, NotifyChannel] = field(default_factory=dict)


def _names(environ: Mapping[str, str], variable: str) -> list[str]:
    names = [name.strip() for name in environ.get(variable, "").split(",") if name.strip()]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise NotifyConfigError(f"{variable} names {', '.join(repeated)} more than once")
    return names


def settings_for(environ: Mapping[str, str], name: str) -> dict[str, str]:
    """The `SORTYARD_NOTIFY_<NAME>_*` variables, the prefix removed (`-` in a name is `_`)."""
    prefix = f"SORTYARD_NOTIFY_{name.upper().replace('-', '_')}_"
    return {key[len(prefix) :]: value for key, value in environ.items() if key.startswith(prefix)}


def _check(name: str, adapter: object) -> None:
    """The class an entry point names holds the port, read without making an instance."""
    missing = [method for method in METHODS if not callable(getattr(adapter, method, None))]
    if missing:
        raise NotifyConfigError(
            f"notify channel {name!r} (entry point group {GROUP}) has no {', '.join(missing)}"
        )
    capabilities = getattr(adapter, "capabilities", None)
    if not isinstance(capabilities, ChannelCapabilities):
        raise NotifyConfigError(
            f"notify channel {name!r} (entry point group {GROUP}) has no static "
            f"ChannelCapabilities `capabilities` (found {type(capabilities).__name__})"
        )


def load_channels(
    environ: Mapping[str, str] = os.environ,
    secret_for: Callable[[str], SecretReader] | None = None,
) -> Channels:
    """The configured channel adapters, checked and constructed. `secret_for(name)` is the
    secret reader handed to adapter `name`; with none, an adapter reading a secret is refused."""
    enabled = _names(environ, ENABLED_ENV)
    draining = _names(environ, DRAINING_ENV)
    both = sorted(set(enabled) & set(draining))
    if both:
        raise NotifyConfigError(
            f"{', '.join(both)} named in both {ENABLED_ENV} and {DRAINING_ENV}; "
            "a channel is either enabled or draining"
        )
    names = enabled + draining
    try:
        adapters = plugins.load_all(GROUP, names)
    except plugins.PluginError as missing:
        raise NotifyConfigError(
            f"{missing.name!r} names no notify channel (entry point group {GROUP}); "
            f"known: {', '.join(missing.known) or '(none)'}"
        ) from None
    for name, adapter in zip(names, adapters, strict=True):
        _check(name, adapter)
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
