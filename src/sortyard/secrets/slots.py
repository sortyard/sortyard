"""The credential kinds Sortyard knows, fixed, and the named credentials each one holds.

A kind (`byos/claude`, `byos/codex`, `byok/anthropic`, `byok/openai`) is fixed: one is never
made up at run time. Each names the files its consumer mounts (Codex's auth file; for Claude
Code and the API keys the environment variable the agent reads, CLAUDE_CODE_OAUTH_TOKEN holding
the long-lived token `claude setup-token` makes), and a put refuses any other. A kind holds
any number of named credentials (owner intent I106: more build lanes, and a way on when one
hits its quota), so a slot is `<kind>/<name>`, e.g. `byok/anthropic/team`.

Reads that want one credential of a kind take `default_name`: the only one, else the one named
`default`, else the first by name. Choosing among several (quota failover) is a later change.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from types import MappingProxyType

#: kind -> the files a put for one of its credentials must carry exactly.
KINDS: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        "byos/claude": ("CLAUDE_CODE_OAUTH_TOKEN",),
        "byos/codex": ("auth.json",),
        "byok/anthropic": ("ANTHROPIC_API_KEY",),
        "byok/openai": ("OPENAI_API_KEY",),
    }
)

DEFAULT = "default"
# Lower-case letters, digits and inner dashes, at most 40: a name is part of a Secret key and of
# a label name (at most 63), and never contains the dot that separates it from the file.
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")


#: kind -> file names it held before (the byos/claude login file, before the token): a write or
#: removal of a credential clears them, and a read of a credential that has only those says so.
RETIRED: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {"byos/claude": (".credentials.json",)}
)


def keys_of(kind: str) -> tuple[str, ...]:
    """The file names of `kind`; a ValueError for a kind that is not one of the four."""
    try:
        return KINDS[kind]
    except KeyError:
        raise ValueError(f"unknown credential kind {kind!r}") from None


def split(slot: str) -> tuple[str, str]:
    """`<kind>/<name>` -> (kind, name); a ValueError for an unknown kind or a malformed name."""
    kind, _, name = slot.rpartition("/")
    keys_of(kind)
    if not NAME.fullmatch(name):
        raise ValueError(
            f"credential name {name!r} must be 1-40 lower-case letters, digits or inner dashes"
        )
    return kind, name


def secret_name(kind: str) -> str:
    """The Kubernetes Secret that holds every credential of `kind`."""
    keys_of(kind)
    return "sortyard-credential-" + kind.replace("/", "-")


def secret_names() -> tuple[str, ...]:
    return tuple(secret_name(kind) for kind in KINDS)


def data_key(name: str, file: str) -> str:
    """The Secret key of one file of a named credential: `<name>.<file>`."""
    return f"{name}.{file}"


def default_name(names: Iterable[str]) -> str | None:
    """The credential a one-credential read takes: the only one, else `default`, else the first
    by name; None when there is none."""
    ordered = sorted(names)
    if len(ordered) <= 1 or DEFAULT not in ordered:
        return ordered[0] if ordered else None
    return DEFAULT
