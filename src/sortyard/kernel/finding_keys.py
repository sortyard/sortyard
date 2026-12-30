"""The keys of review findings: the one form a review's result can name a finding by. The worker
that reads a review's answer and the lane that briefs the next one both take it from here, so a
key a brief hands a reviewer comes back as it was given (R9)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

LIMIT = 80
UNNAMED = "finding"  # the key of a finding whose own is all masked
#: The one redaction (sortyard.redaction.masked), handed in: the kernel imports none.
Mask = Callable[[Any], Any]


def slug(key: object) -> str:
    """`key` as a result carries it; '' when it names nothing. A slug is its own."""
    if not isinstance(key, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:LIMIT].strip("-")


def named(key: object, mask: Mask | None = None) -> str:
    """`key` as a finding is listed under it: masked in its own form, then a slug, which `mask`
    leaves as it is (lower case can make one read as a credential), or `UNNAMED`."""
    said = slug(mask(key) if mask else key)
    if mask and mask(said) != said:
        said = slug(mask(said))
    return said or UNNAMED


def unique(
    found: list[dict[str, Any]], taken: Iterable[str] = (), mask: Mask | None = None
) -> list[dict[str, Any]]:
    """`found` with each key made unique, among them and against `taken` (the recorded keys):
    a key met before gets "-2", "-3"..., cut so that it stays within the limit. One answer
    then never stands for two findings, and a new finding never merges into a recorded one.
    A key the number would make `mask` alter is numbered from what the mask leaves of it, so
    each key comes through a masked result as it is."""
    seen = set(taken)
    for finding in found:
        base = key = finding["key"]
        n = 1
        while key in seen:
            n += 1
            key = f"{base[: LIMIT - len(str(n)) - 1].rstrip('-')}-{n}"
            if mask and mask(key) != key:
                base = key = named(key, mask)
                n = 1
        seen.add(key)
        finding["key"] = key
    return found
