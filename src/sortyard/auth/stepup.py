"""Step-up: whether a live session holds a fresh second factor (SY-DEC-042 (4).5).

`check(session, provider, max_age, now)` answers when the session's second factor was presented
no longer than `max_age` before `now` and its time was known from the factor itself
(`second_factor_at_source` `factor`: the adapter's step-up rule evidenced it). Otherwise it
raises the API's problem:

- 403 `step_up_unavailable` when the configured adapter has no step-up rule, whatever the
  session holds: no re-authentication could satisfy it.
- 401 `step_up_required` when the session's factor time is known only from the authentication
  time (`auth_time`), the token's issue time (`issued_at`), not at all (a session from before
  migration 0047, or one under the I114 waiver), or lies outside the `max_age` interval
  ending at `now` (older than it, or further after `now` than `FACTOR_SKEW`). The person
  steps up through the browser (`POST /v1/auth/start` with `step_up=1`, `sortyard.api.signin`).

`max_age` is SY-DEC-042's `notify.step_up_max_age`: `SORTYARD_NOTIFY_STEP_UP_MAX_AGE` seconds,
300 by default (`max_age_from_env`). Operations that need a fresh factor call `check`.
"""

from __future__ import annotations

import datetime as dt
import os
from collections.abc import Mapping
from typing import Any

from sortyard.api.store import ApiError
from sortyard.auth.ports import FACTOR_SKEW

MAX_AGE_ENV = "SORTYARD_NOTIFY_STEP_UP_MAX_AGE"
DEFAULT_MAX_AGE = dt.timedelta(seconds=300)


def max_age_from_env(env: Mapping[str, str] = os.environ) -> dt.timedelta:
    """The step-up age: `SORTYARD_NOTIFY_STEP_UP_MAX_AGE` seconds (a positive whole number),
    or 300 when unset. A value that is set but not one is a configuration error."""
    raw = env.get(MAX_AGE_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_AGE
    if not raw.isdigit() or int(raw) <= 0:
        raise ValueError(f"{MAX_AGE_ENV} must be a positive whole number of seconds")
    return dt.timedelta(seconds=int(raw))


def fresh(at: dt.datetime, max_age: dt.timedelta, now: dt.datetime) -> bool:
    """Whether a factor presented at `at` lies within the `max_age` interval ending at `now`
    (a time further ahead of `now` than `FACTOR_SKEW`, the clocks' allowed difference, does
    not: it would stay eligible past the window)."""
    return now - max_age <= at <= now + FACTOR_SKEW


def available(provider: Any) -> bool:
    """Whether the configured adapter has a step-up rule."""
    return provider is not None and getattr(provider, "step_up", False) is True


def check(session: Any, provider: Any, max_age: dt.timedelta, now: dt.datetime) -> None:
    """Pass when `session` (a `sortyard.principals.Session`) holds a second factor presented
    within `max_age` of `now` and known from the factor itself; else the API's 401
    `step_up_required`, or 403 `step_up_unavailable` when `provider` has no step-up rule."""
    if not available(provider):
        raise ApiError(
            403,
            "Forbidden",
            "the configured sign-in adapter has no step-up rule, so a fresh second factor "
            "cannot be evidenced",
            "step_up_unavailable",
        )
    at = getattr(session, "second_factor_at", None)
    source = getattr(session, "second_factor_at_source", None)
    if source != "factor" or not isinstance(at, dt.datetime):
        raise ApiError(
            401,
            "Unauthorized",
            "this session holds no second factor known to be fresh; sign in again with it",
            "step_up_required",
        )
    if not fresh(at, max_age, now):
        raise ApiError(
            401,
            "Unauthorized",
            f"this session's second factor is older than {int(max_age.total_seconds())} "
            "seconds; sign in again with it",
            "step_up_required",
        )
