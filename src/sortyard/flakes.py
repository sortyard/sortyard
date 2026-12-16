"""Known-flake signatures matched against a failed check (design of record
docs/decisions/concierge-routine-stops.md, build step 1).

A signature is a reviewed, versioned fact (the `flake-signatures` definition kind,
`sortyard.definitions`): a test id, a regular expression over the check's output and the
evidence that made it known-flaky. `match` is pure: it reads a checked record, never the
registry, and never matches on a test id alone: a match counts only where it depends on the
output, never where the pattern would match any output (empty output included).
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Mapping
from typing import Any


def match(record: Mapping[str, Any], test: str, output: str) -> Mapping[str, Any] | None:
    """The first signature of `record` (a flake-signatures definition's checked record) whose
    test equals `test` and whose pattern is found in `output`, else None. The pattern is judged
    one alternative at a time (`_alternatives`): an alternative that matches the empty text
    matches whatever the output is (`a*`, or the `^$` of `^$|ConnectionResetError`), so it never
    counts, not even where it consumes some text (`a*` on `cat`). Any other alternative counts
    wherever it is found, a zero-width match included: a lookahead such as
    `(?=ConnectionResetError)` is found where its text is, whatever the pattern's other
    alternatives match. So empty output never matches and the test id alone is never enough,
    while the pattern's real alternatives still match."""
    signature: Mapping[str, Any]
    for signature in record.get("signatures", ()):
        if signature.get("test") != test:
            continue
        pattern = signature.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            continue
        try:
            alternatives = _alternatives(pattern)
        except (re.error, RecursionError, OverflowError):
            continue
        for alternative in alternatives:
            if alternative.search("") is None and alternative.search(output) is not None:
                matched: Mapping[str, Any] = signature
                return matched
    return None


def _alternatives(pattern: str) -> list[re.Pattern[str]]:
    """`pattern`'s alternatives (`_split`), each compiled with the whole pattern's flags. Where
    one cannot stand alone (a verbose pattern, whose comments the split does not read, or a
    backreference to another alternative's group), the whole pattern is the one alternative.
    Raises re.error where the pattern does not compile."""
    whole = re.compile(pattern)
    if whole.flags & re.VERBOSE:
        return [whole]
    try:
        return [re.compile(text, whole.flags) for text in _split(pattern)]
    except (re.error, RecursionError, OverflowError):
        return [whole]


# The opening of a group whose text is a pattern of its own: plain, non-capturing or named
# (never a lookaround, conditional or flag group, whose alternatives mean something else).
_GROUP = re.compile(r"\((?:\?:|\?P<[^>]*>)?")


def _split(text: str) -> list[str]:
    """The texts of `text`'s top-level alternatives; an alternative that is one group (plain,
    non-capturing or named) is split into its own in turn. Escapes and character classes are
    read as text, never as a `|` or a parenthesis."""
    bars = _top_level_bars(text)
    if bars is None:
        return [text]
    if bars:
        edges = [-1, *bars, len(text)]
        pieces = (text[a + 1 : b] for a, b in itertools.pairwise(edges))
        return [part for piece in pieces for part in _split(piece)]
    opening = _GROUP.match(text)
    if opening is None or not text.endswith(")"):
        return [text]
    inner = text[opening.end() : -1]
    if not _top_level_bars(inner):
        # Not one group (`(a)(b)` closes before its end), or one with a single alternative.
        return [text]
    return _split(inner)


def _top_level_bars(text: str) -> list[int] | None:
    """The positions of `text`'s `|` outside every group, or None where its parentheses do not
    balance."""
    bars: list[int] = []
    depth, position, in_class = 0, 0, False
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
            continue
        if in_class:
            in_class = char != "]"
        elif char == "[":
            in_class = True
            # A `]` first in a class (after an optional `^`) is a literal.
            position += 1 if text.startswith("^", position + 1) else 0
            position += 1 if text.startswith("]", position + 1) else 0
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return None
        elif char == "|" and depth == 0:
            bars.append(position)
        position += 1
    return bars if depth == 0 else None
