"""The keys of review findings: the one form a review's result can name a finding by. The worker
that reads a review's answer and the lane that briefs the next one both take it from here, so a
key a brief hands a reviewer comes back as it was given (R9)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

LIMIT = 80


def slug(key: object) -> str:
    """`key` as a result carries it; '' when it names nothing. A slug is its own."""
    if not isinstance(key, str):
        return ""
    return re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:LIMIT].strip("-")


def unique(found: list[dict[str, Any]], taken: Iterable[str] = ()) -> list[dict[str, Any]]:
    """`found` with each key made unique, among them and against `taken` (the recorded keys):
    a key met before gets "-2", "-3"..., cut so that it stays within the limit. One answer
    then never stands for two findings, and a new finding never merges into a recorded one."""
    seen = set(taken)
    for finding in found:
        key, n = finding["key"], 1
        while key in seen:
            n += 1
            key = f"{finding['key'][: LIMIT - len(str(n)) - 1].rstrip('-')}-{n}"
        seen.add(key)
        finding["key"] = key
    return found
