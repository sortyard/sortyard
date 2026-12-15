"""Known-flake signatures matched against a failed check (design of record
docs/decisions/concierge-routine-stops.md, build step 1).

A signature is a reviewed, versioned fact (the `flake-signatures` definition kind,
`sortyard.definitions`): a test id, a regular expression over the check's output and the
evidence that made it known-flaky. `match` is pure: it reads a checked record, never the
registry, and never matches on a test id alone: a match counts only where it depends on the
output, never where the pattern would match any output (empty output included).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any


def match(record: Mapping[str, Any], test: str, output: str) -> Mapping[str, Any] | None:
    """The first signature of `record` (a flake-signatures definition's checked record) whose
    test equals `test` and whose pattern is found in `output`, else None. A match that consumes
    some of the output's text is found. An empty match is found only when the pattern does not
    match the empty text: a lookahead such as `(?=ConnectionResetError)` is found where its text
    is, while the empty match of a pattern that matches any output (`a*`, or the `^$` of
    `^$|ConnectionResetError`) finds nothing. So empty output never matches and the test id
    alone is never enough, while the pattern's real alternatives still match."""
    signature: Mapping[str, Any]
    for signature in record.get("signatures", ()):
        if signature.get("test") != test:
            continue
        pattern = signature.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            continue
        try:
            compiled = re.compile(pattern)
        except (re.error, RecursionError, OverflowError):
            continue
        matches_empty: bool | None = None
        for found in compiled.finditer(output):
            if found.end() > found.start():
                return signature
            if matches_empty is None:
                matches_empty = compiled.search("") is not None
            if not matches_empty:
                return signature
    return None
