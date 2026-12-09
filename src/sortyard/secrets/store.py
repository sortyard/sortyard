"""CredentialStore: where a workspace's model credentials live (owner intents I96, I98, I106).

A credential is addressed by its slot, `<kind>/<name>` (`sortyard.secrets.slots`): a kind holds
any number of named credentials. The API adds (put of a new name), rotates (put of an existing
name), removes, lists and describes them, and never reads one back: `describe` and `list` answer
whether a credential is set, which keys it has and when it was last written, never a value.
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


class RetiredCredential(CredentialStoreError):
    """A read of a credential that holds only files of its kind's earlier format
    (`slots.RETIRED`) and none of the current ones: it must be signed in again."""


class StaleFence(CredentialStoreError):
    """A write whose fence (R3: the slot revision its compare-and-set took the slot to) is below
    the one the value in the store already carries, or that carries none: refused, nothing
    written."""


class CredentialStore(Protocol):
    """Every write (`put`, `remove`) carries the `sortyard.secrets.revision.Fence` its
    compare-and-set on the slot's revision in the database gave it (R3,
    `sortyard.secrets.revision.write`, the only maker of one): a store stamps it on what it
    writes, reports it (`describe`'s and `list`'s `fence`), and refuses a write whose fence is
    below the one there (`StaleFence`), so a writer that skips the database (a keeper on this
    port with a revision it read before a removal) is refused here too."""

    def put(
        self, slot: str, files: dict[str, bytes], revision: str | None = None, *, fence: Any
    ) -> dict[str, Any]:
        """Set the named credential `<kind>/<name>` to exactly these files: adds a new name,
        rotates an existing one. The files are the kind's own. Answers the credential as
        `describe` would after the write, from the write itself. `revision` names this write
        (a sign-in's flow id): `describe` and `list` report it until the next write. `fence`:
        the write's (`StaleFence` when the value there carries a later one)."""

    def remove(self, slot: str, *, fence: Any) -> None:
        """Remove one named credential; removing one that is not set is not an error. The
        store keeps ``fence`` as the slot's tombstone (`StaleFence` as `put`)."""

    def describe(self, slot: str) -> dict[str, Any]:
        """`{set, keys, updated_at, status}` of one named credential: never a value. `status` is
        what a keeper last reported of it (a short word, e.g. `valid` or `expired`), or None.
        A write that named a revision adds `revision`; a fenced write adds `fence`, the slot
        revision it wrote at (what a refresh of this value holds).
        Not set: `{set: False, keys: [], updated_at: None, status: None}`."""

    def list(self, kind: str) -> list[dict[str, Any]]:
        """Every set credential of `kind`, by name: `[{name, set, keys, updated_at, status}]`."""

    def read(self, slot: str) -> dict[str, bytes]:
        """A credential's files: `<kind>/<name>`, or a bare kind for its default credential
        (`slots.default_name`). Kernel-side code only; the API never calls this."""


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
