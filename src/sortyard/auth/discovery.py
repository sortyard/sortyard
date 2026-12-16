"""Which auth provider adapter a deployment uses (SY-DEC-028 (1).1).

Adapters are Python entry points of the group `sortyard.auth_providers`, selected by name with
`SORTYARD_AUTH_PROVIDER` (chart: `kernel.auth.provider`), as credential stores are
(`sortyard.secrets.store`). An adapter reads its own settings from the environment: its
factory is called with `environ=`. The built-in name is `oidc` (`sortyard.auth.oidc`), the
default when none is set; it still needs its issuer, client and evidence rule.

`open_provider` is what a service calls at start: an unknown name, a misconfigured adapter, or
one whose capabilities say it cannot assert a second factor raises `AuthConfigError`, and the
service refuses to start.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping

from sortyard import plugins
from sortyard.auth.ports import AuthConfigError, AuthProvider
from sortyard.auth.session import require_capable

GROUP = "sortyard.auth_providers"
ENV = "SORTYARD_AUTH_PROVIDER"
DEFAULT = "oidc"


def _builtin() -> object:
    """The package's own adapter (imported only when its name is asked for), handed to the
    loader as it is for when its entry point is not installed yet."""
    from sortyard.auth.oidc import from_environ

    return from_environ


def resolve(environ: Mapping[str, str] = os.environ) -> Callable[..., AuthProvider]:
    """The factory of the adapter `SORTYARD_AUTH_PROVIDER` names; an unknown name raises."""
    name = (environ.get(ENV) or DEFAULT).strip()
    try:
        loaded = plugins.load(GROUP, name, builtin=_builtin() if name == DEFAULT else None)
    except plugins.PluginError as missing:
        known = sorted(set(missing.known) | {DEFAULT})
        raise AuthConfigError(
            f"{ENV}={name!r} names no auth provider (entry point group {GROUP}); "
            f"known: {', '.join(known)}"
        ) from None
    if not callable(loaded):
        raise AuthConfigError(f"auth provider {name!r} is not callable")
    return loaded


def open_provider(environ: Mapping[str, str] = os.environ) -> AuthProvider:
    """The configured adapter, opened and checked: it must be able to assert a second
    factor. There is no switch to waive that."""
    provider = resolve(environ)(environ=environ)
    return require_capable(provider)
