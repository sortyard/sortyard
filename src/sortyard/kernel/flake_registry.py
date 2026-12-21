"""The flake registry: known flaky tests and their strike counts (sy-flake-auto-recheck)."""

from __future__ import annotations

import threading
import time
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
#
# Every registration, strike, quarantine and fix entry is the scope's (`FlakeScope`): the
# workspace, the project and the repository of the item whose check failed. The same test id in
# another workspace, project or repository is another test: its strikes are never these.

#: The strikes after which a registered flake is quarantined and its fix entry filed.
STRIKES = 2
#: The most time, in seconds, one observation spends matching failures against the registry, all
#: of its checks and tests together (one shared deadline): an operator's signature pattern can
#: cost unbounded time on a crafted output, and the match runs in the shared kernel's sequential
#: observer pass. A test not matched by the deadline is red, not a flake.
MATCH_SECONDS = 5.0


def deadline() -> float:
    """One observation's shared match deadline (a `time.monotonic` instant)."""
    return time.monotonic() + MATCH_SECONDS


def left(until: float) -> float:
    """The seconds left before the deadline `until` (0 once it has passed)."""
    return max(0.0, until - time.monotonic())


@dataclass(frozen=True)
class FlakeScope:
    """Where a flake's state is kept: the workspace, project and repository of the item whose
    check failed (`item`, the one that struck it, is not part of the key)."""

    workspace: str
    project: str
    repository: str
    item: str = ""

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.workspace, self.project, self.repository)


@dataclass(frozen=True)
class Flake:
    """One registered flaky test: its id, its strikes and whether it is quarantined."""

    test: str
    strikes: int = 0
    quarantined: bool = False


#: Whether `test`, failing with `output`, is a registered flake of the scope: its project's
#: flake-signatures definition names it with a pattern found in that output, matched before the
#: deadline (the observation's shared one, `deadline`): a match not done by then is no match.
Registered = Callable[[FlakeScope, str, str, float], bool]


class FlakeRegistry(Protocol):
    """The registry of known flaky tests and their strike counts, apart from any stay or item:
    a strike counts toward the scope's test whatever item's check it failed in."""

    def scope(self, workspace: str, item: str, repository: str) -> FlakeScope | None:
        """The scope of `item`'s check in `repository`, else None (no item: nothing is known)."""
        ...

    def known(self, scope: FlakeScope, test: str, output: str, until: float) -> Flake | None:
        """The scope's registered flake `test`, failing with `output`, else None (an
        unregistered failure, one whose output its signature does not match, or one not
        matched before `until`, the observation's shared match deadline)."""
        ...

    def strike(self, scope: FlakeScope, test: str, run: int, head: str) -> Flake:
        """Record a strike against the scope's `test` for its failure in check run `run`, once
        per run (a look read again is not a new strike). At the `STRIKES`th strike the test is
        quarantined and its fix entry filed, in the same step."""
        ...


def fix_entry(
    scope: FlakeScope, test: str, strikes: int, runs: Iterable[Any], on: date
) -> dict[str, Any]:
    """The fix entry of a test quarantined at its `strikes`th strike."""
    return {
        "kind": "flake-fix",
        "workspace": scope.workspace,
        "project": scope.project,
        "repository": scope.repository,
        "test": test,
        "strikes": strikes,
        "runs": list(runs),
        "filed": on.isoformat(),
        "title": f"Fix the flaky test {test} (quarantined after {STRIKES} strikes)",
    }


class MemoryFlakeRegistry:
    """A flake registry in memory. `registered` says which tests are the scope's flakes (by
    default those `register` named for the scope); `file_fix` files a fix entry, and the entries
    are kept in `fixes`."""

    def __init__(
        self,
        *,
        project: str = "",
        registered: Registered | None = None,
        file_fix: Callable[[Mapping[str, Any]], None] | None = None,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    ) -> None:
        self._lock = threading.Lock()
        self._project = project
        self._names: set[tuple[tuple[str, str, str], str]] = set()
        self._registered = registered
        self._flakes: dict[tuple[tuple[str, str, str], str], Flake] = {}
        self._struck: dict[tuple[tuple[str, str, str], str], list[tuple[int, str]]] = {}
        self._file_fix, self._today = file_fix, today
        self.fixes: list[dict[str, Any]] = []

    def register(self, scope: FlakeScope, test: str) -> None:
        """Register `test` as a known flake of `scope` (no strike)."""
        with self._lock:
            self._names.add((scope.key, test))

    def scope(self, workspace: str, item: str, repository: str) -> FlakeScope | None:
        return FlakeScope(workspace, self._project, repository, item)

    def known(self, scope: FlakeScope, test: str, output: str, until: float) -> Flake | None:
        if self._registered is not None:
            if not self._registered(scope, test, output, until):
                return None
        elif (scope.key, test) not in self._names:
            return None
        if not left(until):
            return None
        with self._lock:
            return self._flakes.get((scope.key, test), Flake(test))

    def state(self, scope: FlakeScope, test: str) -> Flake | None:
        """The scope's kept state of `test` (None before its first strike)."""
        with self._lock:
            return self._flakes.get((scope.key, test))

    def strike(self, scope: FlakeScope, test: str, run: int, head: str) -> Flake:
        key = (scope.key, test)
        with self._lock:
            flake = self._flakes.get(key, Flake(test))
            struck = self._struck.setdefault(key, [])
            if any(n == run for n, _ in struck):
                return flake
            struck.append((run, head))
            flake = Flake(test, flake.strikes + 1, flake.quarantined)
            filed: dict[str, Any] | None = None
            if flake.strikes >= STRIKES and not flake.quarantined:
                flake = Flake(test, flake.strikes, True)
                runs = [{"repository": scope.repository, "run": n, "head": h} for n, h in struck]
                filed = fix_entry(scope, test, flake.strikes, runs, self._today())
                self.fixes.append(filed)
            self._flakes[key] = flake
        if filed is not None and self._file_fix is not None:
            self._file_fix(dict(filed))
        return flake
