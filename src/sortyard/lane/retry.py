"""A backoff loop for a port's calls to a service that drops connections now and then.

An attempt that may be tried again raises `Retryable`, carrying the error to raise once the
budget is spent and, when the service said how long to wait, that wait. Every other exception
passes through at once. Waits grow exponentially, with jitter, and no try starts past the budget:
when the wait (the service's, if it asked for one) would end at or past it, or a sleep wakes
past it, the last error is raised at once. A wait that is no finite number is the backoff's.

The sleep, the clock and the jitter are injectable, so tests run without waiting.
"""

from __future__ import annotations

import logging
import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class Policy:
    """At most `attempts` tries; the n-th wait is `first * 2**(n-1)`, plus up to a quarter of
    it as jitter, and no try starts `budget` seconds or more after the first try began.
    The defaults wait about 4, 8, 16 and 32 seconds: five tries over about two minutes."""

    attempts: int = 5
    first: float = 4.0
    budget: float = 120.0

    def delay(self, tried: int, jitter: float) -> float:
        """The wait after the `tried`-th failed try (from 1); `jitter` is in [0, 1)."""
        base: float = self.first * 2.0 ** (tried - 1)
        return base + base * 0.25 * jitter


STANDARD = Policy()


class Retryable(Exception):
    """An attempt failed in a way that may pass: `error` is raised when no try is left, and
    `wait` is the delay the service asked for (None: the policy's backoff)."""

    def __init__(self, error: Exception, wait: float | None = None, what: str = "") -> None:
        super().__init__(str(error))
        self.error, self.wait, self.what = error, wait, what


def retry(
    attempt: Callable[[], T],
    *,
    policy: Policy = STANDARD,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    jitter: Callable[[], float] = random.random,
) -> T:
    """`attempt()`'s result, tried again on `Retryable` within `policy`; when no try is left,
    the last `Retryable`'s error, raised `from None`."""
    began = clock()
    tried = 0
    while True:
        tried += 1
        try:
            return attempt()
        except Retryable as failed:
            last = failed
        asked = last.wait
        if asked is None or not math.isfinite(asked):  # no wait asked, or one that is no number
            wait = policy.delay(tried, jitter())
        else:
            wait = max(asked, 0.0)
        left = policy.budget - (clock() - began)
        # A wait that would end at or past the budget is not slept: no try is left after it.
        if tried >= policy.attempts or wait >= left:
            raise last.error from None
        # The line names the call and its error only: never a credential or a reply body.
        log.info("try %d of %s failed (%s); again in %.1fs", tried, last.what, last.error, wait)
        sleep(wait)
        if clock() - began >= policy.budget:  # the sleep woke late: no try past the budget
            raise last.error from None
