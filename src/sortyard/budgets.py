"""Budgets' spent (SY-DEC-029 (5).1, (1)): what a budget's scope has spent in the current period,
computed from the `usage` the record step keeps in each stay's `sortyard.item_run.detail`.

One module, so the API's `listBudgets` and sy-budget-need's gate count alike:

- a money budget is charged each stay's ``usage.list_equivalent.amount`` in the budget's own
  currency, never a reported or billed amount (``usage.cost``); a stay priced in another currency
  or not priced at all charges it nothing (no currency conversion);
- a token budget is charged each stay's ``usage.input_tokens + usage.output_tokens``; cache
  tokens are not counted;
- the period is the calendar month in UTC that holds `now`, a stay belonging to the month it
  was entered in; a workspace budget counts every stay of the workspace, a project budget the
  stays of that project's items.

A budget is spent when its spent is at or over its limit; remaining is the limit less spent,
never below zero.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

#: The one period there is (SY-DEC-029 (5).1).
PERIOD = "month"


def period_bounds(now: datetime) -> tuple[datetime, datetime]:
    """The calendar month in UTC holding `now`: its start and the next month's start."""
    now = now.astimezone(UTC)
    start = datetime(now.year, now.month, 1, tzinfo=UTC)
    if now.month == 12:
        return start, datetime(now.year + 1, 1, 1, tzinfo=UTC)
    return start, datetime(now.year, now.month + 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Limit:
    """A budget's limit: money (`amount` in `currency`) or tokens, never both."""

    amount: Decimal | None = None
    currency: str | None = None
    tokens: int | None = None

    @property
    def value(self) -> Decimal:
        return self.amount if self.amount is not None else Decimal(self.tokens or 0)


@dataclass(frozen=True)
class Spend:
    spent: Decimal
    remaining: Decimal
    spent_state: bool
    resets_at: datetime


_SCOPE = (
    " FROM sortyard.item_run AS r JOIN sortyard.item AS i"
    " ON i.workspace_id = r.workspace_id AND i.id = r.item_id"
    " WHERE r.workspace_id = %s AND r.entered_at >= %s AND r.entered_at < %s"
    " AND jsonb_typeof(r.detail -> 'usage') = 'object'"
)

_MONEY = (
    "SELECT coalesce(sum((r.detail -> 'usage' -> 'list_equivalent' ->> 'amount')::numeric), 0)"
    + _SCOPE
    + " AND jsonb_typeof(r.detail -> 'usage' -> 'list_equivalent' -> 'amount') = 'number'"
    " AND r.detail -> 'usage' -> 'list_equivalent' ->> 'currency' = %s"
)

_TOKENS = (
    "SELECT coalesce(sum("
    " CASE WHEN jsonb_typeof(r.detail -> 'usage' -> 'input_tokens') = 'number'"
    "  THEN (r.detail -> 'usage' ->> 'input_tokens')::numeric ELSE 0 END"
    " + CASE WHEN jsonb_typeof(r.detail -> 'usage' -> 'output_tokens') = 'number'"
    "  THEN (r.detail -> 'usage' ->> 'output_tokens')::numeric ELSE 0 END), 0)" + _SCOPE
)


def spent(
    conn: Any, workspace_id: str, scope: str, scope_id: str, limit: Limit, now: datetime
) -> Spend:
    """What the budget of `scope` (`workspace` or `project`, `scope_id` the project's id) with
    `limit` has spent in the calendar month holding `now`."""
    start, resets_at = period_bounds(now)
    args: list[Any] = [workspace_id, start, resets_at]
    if limit.amount is not None:
        sql = _MONEY
        args.append(limit.currency)
    else:
        sql = _TOKENS
    if scope == "project":
        sql += " AND i.project_id = %s"
        args.append(scope_id)
    elif scope != "workspace":
        raise ValueError(f"no spent for a budget of scope {scope!r}")
    row = conn.execute(sql, args).fetchone()
    total = Decimal(row[0]) if row is not None and row[0] is not None else Decimal(0)
    value = limit.value
    return Spend(
        spent=total,
        remaining=max(value - total, Decimal(0)),
        spent_state=total >= value,
        resets_at=resets_at,
    )
