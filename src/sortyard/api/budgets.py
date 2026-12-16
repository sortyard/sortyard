"""Budgets (SY-DEC-029 (5).1, (5).6, build entry 3; sy-budget-api-v2): `listBudgets`,
`putBudget` and `deleteBudget`.

A budget is a record of the workspace (`sortyard.budget`, migration 0049): its scope (the
workspace, or one project), its period (`month`, the calendar month in UTC; the only one) and
its limit, either money (``{"amount", "currency"}``, the list-price money equivalent) or tokens
(``{"tokens"}``: input + output). The record carries no spend: `listBudgets` answers each budget
with `spent`, `remaining`, `spent_state` and `resets_at` for the current period, computed on the
call by `sortyard.budgets`.

- A scope of ``acting_identity`` is refused 422: usage does not yet name acting identities
  (sy-usage-identity enables it).
- A limit with both money and tokens, a non-positive limit, or a period other than ``month`` is
  refused 422.
- `limit_revision` is 1 for a new budget and one more for every write that changes its limit; a
  write that changes nothing else keeps it.
- A workspace budget is written only by a workspace-wide admin; a project-confined admin writes
  its own project's only (SY-DEC-021), and a project-confined reader lists its project's only.

Each write is one AuditLog entry and one ledger Event, in its transaction.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from sortyard import budgets
from sortyard.api import store
from sortyard.api.handlers import Reply, Request, handles, object_body, workspace_wide
from sortyard.api.store import Doc, forbidden, not_found, unprocessable

BUDGET_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
CURRENCY = re.compile(r"[A-Z]{3}")
FIELDS = {"scope", "scope_id", "period", "limit"}
_COLUMNS = (
    "id, scope, scope_id, period, limit_amount, limit_currency, limit_tokens, limit_revision,"
    " updated_by, updated_at"
)
_BUDGETS = f"SELECT {_COLUMNS} FROM sortyard.budget WHERE workspace_id = %s"
_LISTED = f"SELECT workspace_id, {_COLUMNS} FROM sortyard.budget WHERE workspace_id = %s"


def _limit(row: dict[str, Any]) -> budgets.Limit:
    if row["limit_tokens"] is not None:
        return budgets.Limit(tokens=int(row["limit_tokens"]))
    return budgets.Limit(amount=Decimal(row["limit_amount"]), currency=row["limit_currency"])


def _number(value: Decimal) -> int | Decimal:
    """An amount as it is answered and audited: exactly, never through a float (the service
    writes a Decimal as its JSON number, digit for digit)."""
    return int(value) if value == value.to_integral_value(context=budgets.CONTEXT) else value


def _limit_doc(limit: budgets.Limit) -> Doc:
    if limit.tokens is not None:
        return {"tokens": limit.tokens}
    assert limit.amount is not None
    return {"amount": _number(limit.amount), "currency": limit.currency}


def _amount_doc(limit: budgets.Limit, value: Decimal) -> Doc:
    if limit.tokens is not None:
        return {"tokens": int(value)}
    return {"amount": _number(value), "currency": limit.currency}


def _time(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _doc(row: dict[str, Any]) -> Doc:
    return {
        "id": row["id"],
        "scope": row["scope"],
        "scope_id": row["scope_id"],
        "period": row["period"],
        "limit": _limit_doc(_limit(row)),
        "limit_revision": row["limit_revision"],
        "updated_by": row["updated_by"],
        "updated_at": _time(row["updated_at"]),
    }


def _summary(doc: Doc) -> Doc:
    """What the audit log and the ledger keep of a budget: everything but its timestamps, a
    money limit's amount as its exact decimal string (a JSON document there passes through
    floats)."""
    out = {k: doc[k] for k in ("scope", "scope_id", "period", "limit", "limit_revision")}
    if "amount" in out["limit"]:
        out["limit"] = {**out["limit"], "amount": str(out["limit"]["amount"])}
    return out


def _reach(req: Request, scope: str, scope_id: str, what: str) -> None:
    """A workspace budget is a workspace-wide admin's; a project-confined admin reaches its own
    project's only."""
    if scope == "workspace":
        workspace_wide(req.principal, what)
    elif req.principal.project_id is not None and scope_id != req.principal.project_id:
        # Names neither the budget's project nor anything else of it: a stored budget beyond
        # the token's project is not disclosed (only that it is beyond the token's reach).
        raise forbidden(
            f"this token is confined to project {req.principal.project_id!r}:"
            f" {what} beyond it is not reached",
            "project_scope",
        )


@handles("listBudgets")
def list_budgets(req: Request) -> Reply:
    sql, args = _LISTED, [req.workspace_id]
    if req.principal.project_id is not None:
        sql += " AND scope = 'project' AND scope_id = %s"
        args.append(req.principal.project_id)
    start, resets_at = budgets.period_bounds(datetime.now(UTC))
    # One statement, so one snapshot: the budgets and every budget's usage are read together.
    sql = (
        f"SELECT b.*, t.total FROM ({sql}) AS b"
        f" CROSS JOIN LATERAL ({budgets.TOTAL}) AS t ORDER BY b.id"
    )
    items = []
    with req.conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(sql, [*args, start, resets_at]).fetchall()
    for row in rows:
        limit = _limit(row)
        spend = budgets.spend(limit, row["total"], resets_at)
        items.append(
            {
                **_doc(row),
                "spent": _amount_doc(limit, spend.spent),
                "remaining": _amount_doc(limit, spend.remaining),
                "spent_state": spend.spent_state,
                "resets_at": _time(spend.resets_at),
            }
        )
    return Reply(200, {"items": items})


def _budget_id(req: Request) -> str:
    budget_id = req.params["budget_id"]
    if BUDGET_ID.fullmatch(budget_id) is None:
        raise unprocessable(f"{budget_id!r} is not a budget id", "budget_id")
    return budget_id


def _positive(value: Any, what: str) -> Decimal:
    """A money amount, exactly: the body's number is decoded as a Decimal (`_exact_body`),
    never through a float."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise unprocessable(f"{what} must be a positive number", "limit")
    number = Decimal(value)
    if not number.is_finite() or number <= 0:
        raise unprocessable(f"{what} must be a positive number, not {value!r}", "limit")
    # Counted from the number's own digits, never through a context that would round it.
    if not budgets.supported_amount(number):
        raise unprocessable(
            f"{what} must have at most {budgets.MAX_INTEGER_DIGITS} integer digits and at most"
            f" {budgets.MAX_SCALE} decimal places (the supported precision)",
            "limit",
        )
    return number


def _exact_body(req: Request) -> Any:
    """The request's body with its fractional numbers as Decimals: what a JSON number says,
    digit for digit (the router's decoding reads them as floats)."""
    if not req.raw_body:
        return req.body
    try:
        return json.loads(req.raw_body, parse_float=Decimal)
    except (UnicodeDecodeError, ValueError):
        return req.body


def _parse_limit(value: Any) -> budgets.Limit:
    if not isinstance(value, dict):
        raise unprocessable("limit must be money {amount, currency} or tokens {tokens}", "limit")
    money = "amount" in value or "currency" in value
    tokens = "tokens" in value
    if money and tokens:
        raise unprocessable(
            "a budget's limit is either money {amount, currency} or tokens, not both", "limit"
        )
    unknown = set(value) - {"amount", "currency", "tokens"}
    if unknown:
        raise unprocessable(f"unknown limit properties: {sorted(unknown)}", "limit")
    if tokens:
        count = value["tokens"]
        if (
            isinstance(count, bool) or not isinstance(count, int)
            or not 0 < count <= budgets.MAX_TOKENS
        ):  # fmt: skip
            raise unprocessable(
                f"a token limit must be an integer from 1 to {budgets.MAX_TOKENS}, not {count!r}",
                "limit",
            )
        return budgets.Limit(tokens=count)
    if not money:
        raise unprocessable("limit must be money {amount, currency} or tokens {tokens}", "limit")
    currency = value.get("currency")
    if not isinstance(currency, str) or CURRENCY.fullmatch(currency) is None:
        raise unprocessable("a money limit names its currency (ISO 4217, e.g. USD)", "limit")
    return budgets.Limit(amount=_positive(value.get("amount"), "a money limit's amount"),
                         currency=currency)  # fmt: skip


def _project_exists(req: Request, project_id: str) -> None:
    row = req.conn.execute(
        "SELECT 1 FROM sortyard.project WHERE workspace_id = %s AND id = %s",
        (req.workspace_id, project_id),
    ).fetchone()
    if row is None:
        raise unprocessable(
            f"no project {project_id!r} in this workspace: a project budget names a project of"
            " its workspace",
            "scope_id",
        )


@handles("putBudget")
def put_budget(req: Request) -> Reply:
    budget_id = _budget_id(req)
    body = object_body(req)
    unknown = set(body) - FIELDS
    if unknown:
        raise unprocessable(f"unknown properties: {sorted(unknown)}")
    missing = {"scope", "limit"} - set(body)
    if missing:
        raise unprocessable(f"required properties missing: {sorted(missing)}")
    scope = body["scope"]
    if scope == "acting_identity":
        raise unprocessable(
            "a budget of scope acting_identity is not accepted yet: usage does not yet name"
            " acting identities (sy-usage-identity enables it)",
            "scope",
        )
    if scope not in ("workspace", "project"):
        raise unprocessable("scope must be workspace or project", "scope")
    period = body.get("period", budgets.PERIOD)
    if period != budgets.PERIOD:
        raise unprocessable(
            f"period must be month (the calendar month in UTC), not {period!r}", "period"
        )
    scope_id = body.get("scope_id")
    if scope == "workspace":
        if scope_id is not None and scope_id != req.workspace_id:
            raise unprocessable("a workspace budget's scope_id is its workspace's id", "scope_id")
        scope_id = req.workspace_id
    elif not store.is_id(scope_id):
        raise unprocessable("a project budget names its project in scope_id", "scope_id")
    exact = _exact_body(req)
    limit = _parse_limit(exact["limit"] if isinstance(exact, dict) else body["limit"])
    _reach(req, scope, str(scope_id), "a budget")
    if scope == "project":
        _project_exists(req, str(scope_id))
    req.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"budget:{req.workspace_id}:{budget_id}",),
    )
    values = (scope, scope_id, period, limit.amount, limit.currency, limit.tokens)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            _BUDGETS + " AND id = %s FOR UPDATE", (req.workspace_id, budget_id)
        ).fetchone()
        if row is None:
            saved = cursor.execute(
                "INSERT INTO sortyard.budget (workspace_id, id, scope, scope_id, period,"
                " limit_amount, limit_currency, limit_tokens, limit_revision, updated_by)"
                f" VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s) RETURNING {_COLUMNS}",
                (req.workspace_id, budget_id, *values, Jsonb(req.actor)),
            ).fetchone()
        else:
            # The stored one is reached too: a confined admin moves no budget into its project.
            _reach(req, row["scope"], row["scope_id"], f"budget {budget_id!r}")
            changed = _limit(row) != limit
            saved = cursor.execute(
                "UPDATE sortyard.budget SET scope = %s, scope_id = %s, period = %s,"
                " limit_amount = %s, limit_currency = %s, limit_tokens = %s,"
                " limit_revision = limit_revision + %s, updated_by = %s,"
                " updated_at = clock_timestamp()"
                f" WHERE workspace_id = %s AND id = %s RETURNING {_COLUMNS}",
                (*values, 1 if changed else 0, Jsonb(req.actor), req.workspace_id,
                 budget_id),
            ).fetchone()  # fmt: skip
    assert saved is not None
    out = _doc(saved)
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "budget",
        budget_id,
        action="create" if row is None else "update",
        transition="put",
        before=None if row is None else _summary(_doc(row)),
        after=_summary(out),
        facts={"limit_revision": out["limit_revision"]},
    )
    return Reply(201 if row is None else 200, out)


@handles("deleteBudget")
def delete_budget(req: Request) -> Reply:
    budget_id = _budget_id(req)
    with req.conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            _BUDGETS + " AND id = %s FOR UPDATE", (req.workspace_id, budget_id)
        ).fetchone()
        if row is None:
            raise not_found("budget", budget_id)
        _reach(req, row["scope"], row["scope_id"], f"budget {budget_id!r}")
        cursor.execute(
            "DELETE FROM sortyard.budget WHERE workspace_id = %s AND id = %s",
            (req.workspace_id, budget_id),
        )
    store.record(
        req.conn,
        req.workspace_id,
        req.actor,
        "budget",
        budget_id,
        action="delete",
        transition="delete",
        before=_summary(_doc(row)),
        after=None,
        facts={"limit_revision": row["limit_revision"]},
    )
    return Reply(204)
