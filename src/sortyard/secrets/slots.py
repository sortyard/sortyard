"""The credential slots Sortyard knows, fixed: a slot is never made up at run time.

Each slot names the Secret keys its consumer mounts (a file name for a subscription login, an
environment variable name for an API key). `put` refuses any other key, and a slot is stored
under `sortyard-credential-<slot with / as ->` by the Kubernetes store.
"""

from __future__ import annotations

from types import MappingProxyType

#: slot -> the keys a put for it must carry exactly.
SLOTS: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        "byos/claude": (".credentials.json",),
        "byos/codex": ("auth.json",),
        "byok/anthropic": ("ANTHROPIC_API_KEY",),
        "byok/openai": ("OPENAI_API_KEY",),
    }
)


def keys_of(slot: str) -> tuple[str, ...]:
    """The key names of `slot`; a ValueError for a slot that is not one of the four."""
    try:
        return SLOTS[slot]
    except KeyError:
        raise ValueError(f"unknown credential slot {slot!r}") from None


def secret_name(slot: str) -> str:
    keys_of(slot)
    return "sortyard-credential-" + slot.replace("/", "-")


def secret_names() -> tuple[str, ...]:
    return tuple(secret_name(slot) for slot in SLOTS)
