"""CredentialStore: where a workspace's model credentials live (owner intent I96, I98).

The API puts, describes and removes a slot's credential and never reads it back: `describe`
answers whether it is set, which keys it has and when it was last written, never a value.
`read` is for kernel-side code alone (the Codex keeper); nothing under `sortyard.api` calls it.

A store is chosen by the `sortyard.credential_stores` entry point named by
SORTYARD_CREDENTIAL_STORE (default `kubernetes`). The product assumes no particular vault: an
estate that keeps credentials elsewhere registers its own store under that group.
"""

from __future__ import annotations

import inspect
import os
from collections.abc import Callable, Mapping
from importlib import metadata
from typing import Any, Protocol

GROUP = "sortyard.credential_stores"
DEFAULT = "kubernetes"
ENV = "SORTYARD_CREDENTIAL_STORE"


class CredentialStoreError(Exception):
    """A store failed or was misconfigured. Its text never carries a credential value."""


class CredentialStore(Protocol):
    def put(self, slot: str, files: dict[str, bytes]) -> None:
        """Set the slot to exactly these files (a replace; the keys are the slot's own)."""

    def remove(self, slot: str) -> None:
        """Remove the slot's credential; removing one that is not set is not an error."""

    def describe(self, slot: str) -> dict[str, Any]:
        """`{set, keys, updated_at}`: never a value. Not set: `{set: False, keys: [], ...}`."""

    def read(self, slot: str) -> dict[str, bytes]:
        """The slot's files. Kernel-side code only; the API never calls this."""


def resolve(environ: Mapping[str, str] = os.environ) -> Callable[..., CredentialStore]:
    """The factory of the store SORTYARD_CREDENTIAL_STORE names; an unknown name raises.

    The service calls this at start, so a misspelt store stops it there instead of failing
    the first request that needs a credential.
    """
    name = environ.get(ENV) or DEFAULT
    found = [point for point in metadata.entry_points(group=GROUP) if point.name == name]
    if found:
        loaded = found[0].load()
    elif name == DEFAULT:  # the package's own store, before its entry point is installed
        from sortyard.secrets.kubernetes import KubernetesCredentialStore as loaded
    else:
        known = sorted({point.name for point in metadata.entry_points(group=GROUP)} | {DEFAULT})
        raise CredentialStoreError(
            f"{ENV}={name!r} names no credential store (entry point group {GROUP}); "
            f"known: {', '.join(known)}"
        )
    if not callable(loaded):
        raise CredentialStoreError(f"credential store {name!r} is not callable")
    return loaded  # type: ignore[no-any-return]  # open_store passes environ= when it takes one


def open_store(environ: Mapping[str, str] = os.environ) -> CredentialStore:
    """Open the named store; its factory gets `environ=` when it accepts one, else no argument."""
    factory = resolve(environ)
    try:
        params = inspect.signature(factory).parameters.values()
    except (TypeError, ValueError):
        params = {}.values()
    if any(p.name == "environ" or p.kind is p.VAR_KEYWORD for p in params):
        return factory(environ=environ)
    return factory()
