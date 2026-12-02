"""One retry for every network dependency the kernel and its lane ports reach (SY-DEC-017).

`Retrying(port, name)` wraps a port: each public call is retried within the dependency's
budget (`Budget`: 5 attempts over about 2 minutes, exponential backoff with jitter) when it
fails as a dependency that is down fails: no answer (a connection error, a timeout, status 0),
429 or 5xx. A 4xx answer is a real refusal and is never retried. When the budget is spent the
call raises `Unavailable(name)`; the lane runtime turns that into the observation
`dependency-unavailable: <name>` and the item waits on `dependency:<name>`, not in a decision.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

NEED_PREFIX = "dependency:"
ALERT_AFTER = 1800.0  # seconds a dependency may be unavailable before one alert is raised


class Unavailable(Exception):
    """The dependency `name` did not answer within its budget."""

    def __init__(self, name: str) -> None:
        super().__init__(f"dependency-unavailable: {name}")
        self.name = name


@dataclass(frozen=True)
class Budget:
    """`attempts` calls, waiting `first` seconds, then twice as long each time, each wait
    spread by `jitter` (a fraction): 8 + 16 + 32 + 64 = 120 s for the default."""

    attempts: int = 5
    first: float = 8.0
    jitter: float = 0.2


def transient(error: Exception) -> bool:
    """Whether the dependency, not the request, failed: no answer, 429 or 5xx."""
    status = getattr(error, "status", None)
    if isinstance(status, int):
        return status in (0, 429) or status >= 500
    return isinstance(error, OSError)  # ConnectionError and timeouts are OSErrors


def call(
    name: str,
    action: Callable[[], Any],
    budget: Budget = Budget(),
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
) -> Any:
    for attempt in range(budget.attempts):
        try:
            return action()
        except Exception as error:
            if not transient(error):
                raise
            if attempt + 1 == budget.attempts:
                raise Unavailable(name) from error
        sleep(budget.first * 2**attempt * (1 + budget.jitter * (2 * rng() - 1)))
    raise Unavailable(name)  # no attempts were allowed


class Retrying:
    """`port` with every public method call retried by `call` under the dependency's `name`."""

    def __init__(self, port: Any, name: str, budget: Budget = Budget(), **more: Any) -> None:
        self._port, self._name, self._budget, self._more = port, name, budget, more

    def __getattr__(self, attribute: str) -> Any:
        found = getattr(self._port, attribute)
        if attribute.startswith("_") or not callable(found):
            return found
        return lambda *a, **k: call(self._name, lambda: found(*a, **k), self._budget, **self._more)


class Dependencies(Protocol):
    """What the world outside says of a dependency; `sortyard.services.dependencies` is the real
    one. `answers`: one attempt, no retry. `watch`: whether it answers, closing the outage's
    alert if so, else raising it (once per dependency and outage) when the wait that began at
    `since` (ISO 8601) is longer than ALERT_AFTER."""

    def answers(self, name: str) -> bool: ...

    def watch(self, tenant: str, name: str, since: str) -> bool: ...


class Nothing:
    """No outside world: every dependency answers."""

    def answers(self, name: str) -> bool:
        return True

    def watch(self, tenant: str, name: str, since: str) -> bool:
        return True
