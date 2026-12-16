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


#: The bounds a limit is stored within (migration 0049): a token limit is a bigint, a money
#: limit's amount below 10^18 with at most 18 decimal places.
MAX_TOKENS = 2**63 - 1
MAX_AMOUNT = Decimal(10) ** 18
MAX_SCALE = 18

#: One budget's total this period, as a LATERAL subquery over the budget row aliased ``b``
#: (its ``workspace_id``, ``scope``, ``scope_id``, ``limit_currency`` and ``limit_tokens``),
#: taking the period's start and end as its two parameters. A money budget totals each stay's
#: list_equivalent amount in its currency; a token budget its input + output tokens.
TOTAL = (
    "SELECT CASE WHEN b.limit_tokens IS NOT NULL THEN coalesce(sum("
    " CASE WHEN jsonb_typeof(r.detail -> 'usage' -> 'input_tokens') = 'number'"
    "  THEN (r.detail -> 'usage' ->> 'input_tokens')::numeric ELSE 0 END"
    " + CASE WHEN jsonb_typeof(r.detail -> 'usage' -> 'output_tokens') = 'number'"
    "  THEN (r.detail -> 'usage' ->> 'output_tokens')::numeric ELSE 0 END), 0)"
    " ELSE coalesce(sum((r.detail -> 'usage' -> 'list_equivalent' ->> 'amount')::numeric)"
    "  FILTER (WHERE jsonb_typeof(r.detail -> 'usage' -> 'list_equivalent' -> 'amount')"
    "   = 'number' AND r.detail -> 'usage' -> 'list_equivalent' ->> 'currency'"
    "   = b.limit_currency), 0) END AS total"
    " FROM sortyard.item_run AS r JOIN sortyard.item AS i"
    " ON i.workspace_id = r.workspace_id AND i.id = r.item_id"
    " WHERE r.workspace_id = b.workspace_id AND r.entered_at >= %s AND r.entered_at < %s"
    " AND jsonb_typeof(r.detail -> 'usage') = 'object'"
    " AND (b.scope = 'workspace' OR (b.scope = 'project' AND i.project_id = b.scope_id))"
)


def spend(limit: Limit, total: Any, resets_at: datetime) -> Spend:
    """A budget's Spend from its period's `total` (what `TOTAL` answers)."""
    spent_total = Decimal(total) if total is not None else Decimal(0)
    value = limit.value
    return Spend(
        spent=spent_total,
        remaining=max(value - spent_total, Decimal(0)),
        spent_state=spent_total >= value,
        resets_at=resets_at,
    )


def spent(
    conn: Any, workspace_id: str, scope: str, scope_id: str, limit: Limit, now: datetime
) -> Spend:
    """What the budget of `scope` (`workspace` or `project`, `scope_id` the project's id) with
    `limit` has spent in the calendar month holding `now`."""
    if scope not in ("workspace", "project"):
        raise ValueError(f"no spent for a budget of scope {scope!r}")
    start, resets_at = period_bounds(now)
    row = conn.execute(
        "SELECT t.total FROM (SELECT %s::text AS workspace_id, %s::text AS scope,"
        " %s::text AS scope_id, %s::text AS limit_currency, %s::bigint AS limit_tokens) AS b"
        f" CROSS JOIN LATERAL ({TOTAL}) AS t",
        (workspace_id, scope, scope_id, limit.currency, limit.tokens, start, resets_at),
    ).fetchone()
    return spend(limit, None if row is None else row[0], resets_at)
