"""The usage parser port (SY-DEC-029 (6).2).

A parser reads one agent CLI's attested output, the command's own standard output and its exit
status (SY-DEC-012), and nothing else: no stderr, no file the agent can write.

    parse(agent, stdout, exit_code) -> ParsedUsage | None

`None`: the output carries no usage. `UsageUnreadable(reason)`: the output is recognised but
cannot be read. Core records neither as zeros, and neither fails the stay.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol

Billing = Literal["api", "subscription", "unknown"]
BILLINGS: tuple[Billing, ...] = ("api", "subscription", "unknown")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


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
class ParsedUsage:
    """What one stay used, as the agent CLI said it. `input_tokens` are the input tokens not
    read from or written to a cache; the cache tokens are counted apart. `model` is None when the
    output does not name it (the worker then takes the model the launcher chose, if any)."""

    provider: str
    model: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    wall_seconds: float | None
    reported_cost: Money | None
    billing: Billing

    def __post_init__(self) -> None:
        for name in TOKEN_FIELDS:
            count = getattr(self, name)
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise UsageUnreadable(f"{name} is not a count: {count!r}")
        if self.billing not in BILLINGS:
            raise UsageUnreadable(f"billing {self.billing!r} is none of {BILLINGS}")
        if self.reported_cost is not None and not (
            self.reported_cost.amount.is_finite() and self.reported_cost.amount >= 0
        ):
            raise UsageUnreadable(f"reported cost {self.reported_cost.amount} is not an amount")


class UsageParser(Protocol):
    """Reads one agent CLI's attested output into its usage."""

    def parse(self, agent: str, stdout: str, exit_code: int) -> ParsedUsage | None: ...
