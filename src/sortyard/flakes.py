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
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol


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


# --- the flake registry: known flaky tests and their strikes (sy-flake-auto-recheck) ----------
#
# Owner I141: a flaky test gets two strikes, then a fix or quarantine with a ticket the same day;
# never just rerun. A red check whose failing tests are all registered flakes is rechecked once
# (the first strike); at the second strike the test is quarantined (it no longer holds a check
# red) and a fix entry is filed the same day, and the item goes on. A failure not in the registry
# is red as before and goes to a fix and, with no progress, to a person.

#: The strikes after which a registered flake is quarantined and its fix entry filed.
STRIKES = 2


@dataclass(frozen=True)
class Flake:
    """One registered flaky test: its id, its strikes and whether it is quarantined."""

    test: str
    strikes: int = 0
    quarantined: bool = False


class FlakeRegistry(Protocol):
    """The registry of known flaky tests and their strike counts, apart from any stay or item:
    a strike counts toward the test whatever item's check it failed in."""

    def known(self, test: str) -> Flake | None:
        """The registered flake `test`, else None (an unregistered failure)."""
        ...

    def strike(self, test: str, repository: str, run: int, head: str) -> Flake:
        """Record a strike against the registered `test` for its failure in check run `run`,
        once per run (a look read again is not a new strike). At the `STRIKES`th strike the test
        is quarantined and its fix entry filed, in the same step. Raises KeyError for a test
        not registered."""
        ...


class MemoryFlakeRegistry:
    """A flake registry in memory. `file_fix` files a fix entry (a mapping of the test, its
    strikes, the runs that struck it and the date filed); the entries are kept in `fixes`."""

    def __init__(
        self,
        tests: Iterable[str] = (),
        *,
        file_fix: Callable[[Mapping[str, Any]], None] | None = None,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    ) -> None:
        self._lock = threading.Lock()
        self._flakes: dict[str, Flake] = {test: Flake(test) for test in tests}
        self._struck: dict[str, list[tuple[str, int, str]]] = {test: [] for test in tests}
        self._file_fix, self._today = file_fix, today
        self.fixes: list[dict[str, Any]] = []

    def register(self, test: str) -> Flake:
        """Register `test` as a known flake (no strike); a registered one is kept as it is."""
        with self._lock:
            self._struck.setdefault(test, [])
            return self._flakes.setdefault(test, Flake(test))

    @classmethod
    def from_signatures(cls, record: Mapping[str, Any], **kwargs: Any) -> MemoryFlakeRegistry:
        """A registry of the tests a flake-signatures definition's checked record names."""
        tests = [s.get("test") for s in record.get("signatures", ()) if isinstance(s, Mapping)]
        return cls([t for t in tests if isinstance(t, str) and t], **kwargs)

    def known(self, test: str) -> Flake | None:
        with self._lock:
            return self._flakes.get(test)

    def strike(self, test: str, repository: str, run: int, head: str) -> Flake:
        with self._lock:
            flake = self._flakes[test]
            struck = self._struck[test]
            if any(r == repository and n == run for r, n, _ in struck):
                return flake
            struck.append((repository, run, head))
            flake = Flake(test, flake.strikes + 1, flake.quarantined)
            filed: dict[str, Any] | None = None
            if flake.strikes >= STRIKES and not flake.quarantined:
                flake = Flake(test, flake.strikes, True)
                filed = {
                    "kind": "flake-fix",
                    "test": test,
                    "strikes": flake.strikes,
                    "runs": [{"repository": r, "run": n, "head": h} for r, n, h in struck],
                    "filed": self._today().isoformat(),
                    "title": f"Fix the flaky test {test} (quarantined after {STRIKES} strikes)",
                }
                self.fixes.append(filed)
            self._flakes[test] = flake
        if filed is not None and self._file_fix is not None:
            self._file_fix(dict(filed))
        return flake
