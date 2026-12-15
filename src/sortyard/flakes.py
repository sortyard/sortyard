"""Known-flake signatures matched against a failed check (design of record
docs/decisions/concierge-routine-stops.md, build step 1).

A signature is a reviewed, versioned fact (the `flake-signatures` definition kind,
`sortyard.definitions`): a test id, a regular expression over the check's output and the
evidence that made it known-flaky. `match` is pure: it reads a checked record, never the
registry, and never matches on a test id alone.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any


def match(record: Mapping[str, Any], test: str, output: str) -> Mapping[str, Any] | None:
    """The first signature of `record` (a flake-signatures definition's checked record) whose
    test equals `test` and whose pattern is found in `output`, else None. A signature whose
    pattern finds empty output (which the registry refuses) never matches: the test id alone is
    never enough."""
    signature: Mapping[str, Any]
    for signature in record.get("signatures", ()):
        if signature.get("test") != test:
            continue
        pattern = signature.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            continue
        try:
            compiled = re.compile(pattern)
        except re.error:
            continue
        if compiled.search("") is None and compiled.search(output) is not None:
            return signature
    return None
