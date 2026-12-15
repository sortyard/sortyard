"""Known-flake signatures matched against a failed check (design of record
docs/decisions/concierge-routine-stops.md, build step 1).

A signature is a reviewed, versioned fact (the `flake-signatures` definition kind,
`sortyard.definitions`): a test id, a regular expression over the check's output and the
evidence that made it known-flaky. `match` is pure: it reads a checked record, never the
registry, and never matches on a test id alone: only a non-empty match in the output counts.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any


def match(record: Mapping[str, Any], test: str, output: str) -> Mapping[str, Any] | None:
    """The first signature of `record` (a flake-signatures definition's checked record) whose
    test equals `test` and whose pattern is found in `output`, else None. A pattern is found only
    where it matches some of the output's text: an empty match (of `a*`, or the `^$` of
    `^$|ConnectionResetError`) finds nothing, so empty output never matches and the test id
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
        if any(found.end() > found.start() for found in compiled.finditer(output)):
            return signature
    return None
