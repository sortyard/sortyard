"""The usage parser port (SY-DEC-029 (6).2).

A parser reads one agent CLI's attested output, the command's own standard output and its exit
status (SY-DEC-012), and nothing else: no stderr, no file the agent can write.

    parse(agent, stdout, exit_code) -> ParsedUsage | None

`None`: the output carries no usage. `UsageUnreadable(reason)`: the output is recognised but
cannot be read. Core records neither as zeros, and neither fails the stay.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol

Billing = Literal["api", "subscription", "unknown"]
BILLINGS: tuple[Billing, ...] = ("api", "subscription", "unknown")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


# The smallest exponent an amount (a reported cost, a price rate) may need to be written exactly:
# with amounts no larger than a float holds, a total of them is then kept exactly in
# `record.EXACT_DIGITS` digits. An amount needing a smaller exponent is not one this port reads.
SMALLEST_EXPONENT = -9000
# The largest exponent a reported amount may have: past a float's range is read (the record
# keeps the exact text), and a total of amounts between the two is still kept exactly.
LARGEST_EXPONENT = 9000


def exponent(value: Decimal) -> int:
    """The exponent of `value`'s last significant digit (trailing zeros written are not one)."""
    _, digits, exp = value.as_tuple()
    assert isinstance(exp, int)
    kept = len(digits)
    while kept > 1 and digits[kept - 1] == 0:
        kept -= 1
    return exp + len(digits) - kept


class UsageUnreadable(Exception):
    """The output is one the parser recognises, but its usage cannot be read."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str


@dataclass(frozen=True)
class ModelTokens:
    """One model's share of a stay's tokens, when the CLI reports them by model (a stay that
    used a second model for small tasks): each is priced at its own model's price."""

    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int

    def __post_init__(self) -> None:
        _counts(self)


def _counts(found: object) -> None:
    for name in TOKEN_FIELDS:
        count = getattr(found, name)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise UsageUnreadable(f"{name} is not a count: {count!r}")


@dataclass(frozen=True)
class ParsedUsage:
    """What one stay used, as the agent CLI said it. `input_tokens` are the input tokens not
    read from or written to a cache; the cache tokens are counted apart. `model` is None when the
    output does not name it (the worker then takes the model the launcher chose, if any).
    `by_model`, when the CLI reports tokens by model: each model's share, whose sum the four
    counts are (`model` is the main one); the stay's list price is the sum of their prices."""

    provider: str
    model: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    wall_seconds: float | None
    reported_cost: Money | None
    billing: Billing
    by_model: tuple[ModelTokens, ...] = ()

    def __post_init__(self) -> None:
        _counts(self)
        if self.wall_seconds is not None and not (
            isinstance(self.wall_seconds, int | float)
            and not isinstance(self.wall_seconds, bool)
            and math.isfinite(self.wall_seconds)
            and self.wall_seconds >= 0
        ):
            raise UsageUnreadable(f"wall seconds {self.wall_seconds!r} is not a duration")
        if self.billing not in BILLINGS:
            raise UsageUnreadable(f"billing {self.billing!r} is none of {BILLINGS}")
        if self.reported_cost is not None and not (
            self.reported_cost.amount.is_finite() and self.reported_cost.amount >= 0
        ):
            raise UsageUnreadable(f"reported cost {self.reported_cost.amount} is not an amount")
        amount = self.reported_cost.amount if self.reported_cost is not None else Decimal(0)
        # Any parser's amount (an extension's too, not only one read by `_json.money`): digits
        # past these no total keeps exactly, so a sum would round the charge away.
        if amount and amount.adjusted() > LARGEST_EXPONENT:
            raise UsageUnreadable(f"reported cost {amount} has digits past 1e{LARGEST_EXPONENT}")
        if amount and exponent(amount) < SMALLEST_EXPONENT:
            raise UsageUnreadable(f"reported cost {amount} has digits past 1e{SMALLEST_EXPONENT}")


class UsageParser(Protocol):
    """Reads one agent CLI's attested output into its usage."""

    def parse(self, agent: str, stdout: str, exit_code: int) -> ParsedUsage | None: ...
