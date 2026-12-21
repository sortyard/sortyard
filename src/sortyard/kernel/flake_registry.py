"""The flake registry: known flaky tests and their strike counts (sy-flake-auto-recheck)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol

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
