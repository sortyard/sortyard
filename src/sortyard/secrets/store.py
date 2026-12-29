"""CredentialStore: where a workspace's model credentials' values live (owner intents I96, I98,
I106; R3 of the runner doctrine).

A credential is addressed by its slot, `<kind>/<name>` (`sortyard.secrets.slots`): a kind holds
any number of named credentials. A store holds values only, each written once as an object of
its own (`create`) and never modified: which value a slot holds, its revision and its owner are
the database's (`sortyard.secrets.revision`, migration 0032), where one compare-and-set moves
the slot's pointer to a new value. The API adds, rotates, removes, lists and describes
credentials through that module (`revision.Slots`), never reading a value back; `fetch` is for
kernel-side code alone (a Job's launch copies the value it runs on; nothing under
`sortyard.api` calls it).

A store is chosen by the `sortyard.credential_stores` entry point named by
SORTYARD_CREDENTIAL_STORE (default `kubernetes`). The product assumes no particular vault: an
estate that keeps credentials elsewhere registers its own store under that group.
"""

from __future__ import annotations

import inspect
import os
from collections.abc import Callable, Mapping
from typing import Protocol

from sortyard import plugins

GROUP = "sortyard.credential_stores"
DEFAULT = "kubernetes"
ENV = "SORTYARD_CREDENTIAL_STORE"


class CredentialStoreError(Exception):
    """A store failed or was misconfigured. Its text never carries a credential value."""


class Unconfirmed(CredentialStoreError):
    """A write was sent and its answer did not come: whether it was made is not known. Any other
    `CredentialStoreError` of a write says that it was not made."""


class RetiredCredential(CredentialStoreError):
    """A read of a credential that holds only files of its kind's earlier format
    (`slots.RETIRED`) and none of the current ones: it must be signed in again."""


class StaleFence(CredentialStoreError):
    """Kept for callers that catch it; no store raises it (a store write makes nothing live)."""


class CredentialStore(Protocol):
    """Values only, each its own object, never modified. Nothing a store does makes a value a
    slot's: only the compare-and-set in the database does (`sortyard.secrets.revision.write`)."""

    def create(self, ref: str, slot: str, files: Mapping[str, bytes]) -> None:
        """Write a new value object ``ref`` holding exactly the files of ``slot``'s kind. An
        object of that ref already there is not an error (a write retried under its own ref)."""

    def discard(self, ref: str) -> None:
        """Delete the value object ``ref``; one that is gone already is not an error."""

    def fetch(self, ref: str) -> dict[str, bytes]:
        """The files of the value object ``ref`` (kernel-side only). `CredentialStoreError`
        when there is none."""


def _builtin() -> object:
    """The package's own store (imported only when its name is asked for), handed to the
    loader as it is for when its entry point is not installed yet."""
    from sortyard.secrets.kubernetes import KubernetesCredentialStore

    return KubernetesCredentialStore


def resolve(environ: Mapping[str, str] = os.environ) -> Callable[..., CredentialStore]:
    """The factory of the store SORTYARD_CREDENTIAL_STORE names; an unknown name raises.

    The service calls this at start, so a misspelt store stops it there instead of failing
    the first request that needs a credential.
    """
    name = environ.get(ENV) or DEFAULT
    try:
        loaded = plugins.load(GROUP, name, builtin=_builtin() if name == DEFAULT else None)
    except plugins.PluginError as missing:
        known = sorted(set(missing.known) | {DEFAULT})
        raise CredentialStoreError(
            f"{ENV}={name!r} names no credential store (entry point group {GROUP}); "
            f"known: {', '.join(known)}"
        ) from None
    if not callable(loaded):
        raise CredentialStoreError(f"credential store {name!r} is not callable")
    return loaded  # open_store passes environ= when it takes one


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
