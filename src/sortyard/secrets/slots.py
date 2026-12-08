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

import hashlib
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


#: The characters a typed name's spaces are made of, here and in the console's
#: slugifyCredentialName: JavaScript's \s set, spelled out, because Python's \s is a
#: different set (it has \x85 and lacks \ufeff) and the same typed name must slugify
#: the same way on both sides.
_SPACES = " \t\n\v\f\r\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def slugify(name: str) -> str:
    """The stored form of a credential name a person typed (owner ruling, 2026-12-04).

    A stored name is a slug (NAME above: it is part of a Secret key and of a label name),
    but a person adding a subscription types a name, not a slug — so the name is normalized
    instead of refused: lower-cased, spaces and underscores become dashes, any other
    character is dropped, dashes are collapsed and trimmed, and the result is cut to 40
    characters on a dash boundary where one is in reach. The empty string when nothing
    usable remains; the caller refuses then, asking for a name with a letter or a digit.

    A name that already matches NAME is a stored name and comes back unchanged —
    team--blue stays team--blue: normalizing it would address a different credential.
    Idempotent.
    """
    if NAME.fullmatch(name):
        return name
    slug = re.sub(f"[{_SPACES}_]+", "-", name.lower())
    slug = re.sub(r"[^a-z0-9-]", "", slug)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    if len(slug) > 40:
        cut = slug[:40]
        if slug[40] != "-" and "-" in cut:
            head = cut[: cut.rfind("-")]
            if head:
                cut = head
        slug = cut.rstrip("-")
    return slug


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


#: A personal credential's store name (SY-DEC-028 (3); sortyard.credential_precedence):
#: `p-<the first 8 hex of the SHA-256 of its workspace and owner>-<name>`. A new shared
#: credential never takes a name of this shape. The shape alone never makes a stored credential
#: personal: a shared credential stored under such a name before the reservation keeps being
#: the workspace's. What is personal is what the registry (`sortyard.model_credential`) says.
PERSONAL = re.compile(r"p-[0-9a-f]{8}-.+")


def personal_name(workspace_id: str, owner_id: str, name: str) -> str:
    """The store name of `owner_id`'s personal credential `name` in `workspace_id`; a
    ValueError when the two do not fit a store name (a personal name is at most 29
    characters). Two owners, or one owner in two workspaces, take different names, but for an
    8-hex collision, which the registry refuses rather than share a slot."""
    owner = hashlib.sha256(f"{workspace_id}\0{owner_id}".encode()).hexdigest()[:8]
    stored = f"p-{owner}-{name}"
    if not NAME.fullmatch(name) or not NAME.fullmatch(stored):
        raise ValueError(
            f"a personal credential name {name!r} must be 1-29 lower-case letters, digits or"
            " inner dashes"
        )
    return stored


#: A personal credential's id (`<source>/<provider>/<personal_name>`), or its store name alone,
#: quoted or not, in a text.
_PERSONAL_IN_TEXT = re.compile(r"'?\b(?:[a-z]+/[a-z0-9-]+/)?p-[0-9a-f]{8}-[a-z0-9-]*'?")


def withhold_personal(text: str) -> str:
    """``text`` with every personal credential's id in it replaced by "a personal credential":
    a personal credential's id is its owner's alone (SY-DEC-028 (3)), and a text that names
    one (why a pin of it stopped a stage) may be read by anyone who reads the item."""
    return _PERSONAL_IN_TEXT.sub("a personal credential", text)


def is_reserved(name: str) -> bool:
    """Whether a store name has a personal credential's shape: a new shared credential may
    not take it."""
    return PERSONAL.fullmatch(name) is not None
