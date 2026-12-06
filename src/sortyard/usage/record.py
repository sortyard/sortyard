"""The usage record of one stay (SY-DEC-029 (1), (2)) and what totals read from records.

`record` makes the record from what a parser read and the price table, once, when the stay
ends: a total read later never reprices it (`price_version` and `price_as_of` say which prices
it was computed with).

`cost` is what the stay cost as money, for display; `cost.basis` is one of:

- `reported`: the agent reported a cost and billing is established as `api`: kept as given;
- `unclassified`: a cost was reported but billing is unknown: kept as data, never billed money;
- `list_equivalent`: a subscription stay: its tokens at the table's list price, not billed;
- `computed`: an API (or unknown-billing) stay with no reported cost, priced from the table;
- `unknown`: there is nothing to show as money (no reported cost and no price): amount null.

`list_equivalent` is the tokens at list price, for every stay whose model has a price (null
otherwise): the only amount a budget is charged, whatever `cost` says. A reported cost on a
subscription is kept in `reported_cost` and is not billed money.

Classification (point (2)): a stay is `api` only when billing is established. Before
SY-DEC-028's run binding exists that is the parser's `billing`; a binding's credential kind will
win over it (`byok`: api, `byos`: subscription), the parser's value then kept in
`parser_billing`. The billed-basis total (`totals`) takes only `cost` of stays classified `api`.
"""

from __future__ import annotations

import hashlib
import math
import sys
from collections.abc import Iterable, Mapping
from decimal import MAX_EMAX, MIN_EMIN, Decimal, localcontext
from typing import Any

from sortyard.usage.ports import TOKEN_FIELDS, Billing, Money, ParsedUsage
from sortyard.usage.prices import PriceTable

BASES = ("reported", "computed", "list_equivalent", "unclassified", "unknown")
# The bounds of a name in the record: the record rides in a termination message of 4096 bytes.
NAME_LIMIT = 80


def writable(value: Any) -> bool:
    """Whether `value` is JSON PostgreSQL's jsonb takes: no number that is not finite, and no
    string (key or value) holding NUL or a lone surrogate, which jsonb refuses (escaped or not),
    so a record holding one would block the transition its stay's detail is written with."""
    if isinstance(value, str):
        if "\x00" in value:
            return False
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, Mapping):
        return all(writable(key) and writable(item) for key, item in value.items())
    if isinstance(value, list | tuple):
        return all(writable(item) for item in value)
    return value is None or isinstance(value, bool | int)


def _exactly(value: Decimal, currency: str | None) -> dict[str, Any]:
    """An amount as the record keeps it: never rounded (a cost below the millionth, one
    cache-read token at list price, say, is kept, not made zero). `amount` is the nearest JSON
    number; when that is not the amount itself (more digits than a float holds), `exact` keeps
    the amount as its decimal text, which totals read. An amount past the largest float (tokens
    at an accepted rate can reach it) has `amount` the largest float, never infinity, which JSON
    cannot hold: `exact` keeps it."""
    try:
        amount = float(value)
    except OverflowError:
        amount = math.inf
    if not math.isfinite(amount):
        amount = math.copysign(sys.float_info.max, amount)
    made: dict[str, Any] = {"amount": amount, "currency": currency}
    if Decimal(repr(made["amount"])) != value:
        made["exact"] = str(value)
    return made


def _money(value: Decimal | None, currency: str | None) -> dict[str, Any] | None:
    return None if value is None else _exactly(value, currency)


def _given(reported: Money) -> dict[str, Any]:
    """A reported amount as given."""
    return _exactly(reported.amount, reported.currency[:NAME_LIMIT])


def _listed(
    parsed: ParsedUsage, table: PriceTable, name: str | None
) -> tuple[Any, Any, dict[str, str]]:
    """The tokens at list price, its currency, the price entry that dates it, and each priced
    model's entry date: by model when the parser gives each model's share (each at its own
    price; none when one has no price or their currencies differ; the dating entry is the main
    model's, `name`, never a side model's), else all of them at the price of `name`."""
    if not parsed.by_model:
        price = table.price(parsed.provider, name)
        tokens = [getattr(parsed, field) for field in TOKEN_FIELDS]
        return (price.cost(*tokens), price, {}) if price else (None, None, {})
    total, first, main = Decimal(0), None, None
    dates: dict[str, str] = {}
    for share in parsed.by_model:
        price = table.price(parsed.provider, share.model)  # the whole name: a cut one may
        # be another model's
        if price is None or (first is not None and price.currency != first.currency):
            return None, None, {}
        first = first or price
        if share.model == name:
            main = price
        dates[share.model] = price.as_of  # by the whole name: two cut alike are two models
        total = _sum(total, price.cost(*(getattr(share, field) for field in TOKEN_FIELDS)))
    return total, main or first, dates


def record(
    parsed: ParsedUsage,
    table: PriceTable,
    *,
    model: str | None = None,
    wall_seconds: float | None = None,
    bound: Billing | None = None,
) -> dict[str, Any]:
    """The usage record of a stay. `model` is the model when the output named none (the one
    the launcher chose); `wall_seconds` the worker's own measure when the parser has none;
    `bound` the billing a run binding establishes (SY-DEC-028 (3)), which wins over the parser."""
    whole = parsed.model or model or None  # priced by its whole name, recorded cut
    name = (whole or "")[:NAME_LIMIT] or None
    billing: Billing = bound or parsed.billing
    tokens = {field: getattr(parsed, field) for field in TOKEN_FIELDS}
    listed, price, dates = _listed(parsed, table, whole)
    currency = price.currency if price else None
    if wall_seconds is not None and not (math.isfinite(wall_seconds) and wall_seconds >= 0):
        wall_seconds = None
    reported = parsed.reported_cost
    if billing == "subscription":
        basis = "list_equivalent" if listed is not None else "unknown"
        cost = _money(listed, currency)
    elif reported is not None:
        basis = "reported" if billing == "api" else "unclassified"
        cost = _given(reported)
    elif listed is not None:
        basis, cost = "computed", _money(listed, currency)
    else:
        basis, cost = "unknown", None
    made: dict[str, Any] = {
        "provider": parsed.provider[:NAME_LIMIT],
        "model": name,
        **tokens,
        "wall_seconds": parsed.wall_seconds if parsed.wall_seconds is not None else wall_seconds,
        "billing": billing,
        "cost": {
            "amount": cost["amount"] if cost else None,
            "currency": cost["currency"] if cost else None,
            "basis": basis,
            **({"exact": cost["exact"]} if cost and "exact" in cost else {}),
        },
        "list_equivalent": _money(listed, currency),
        "source": "reported" if basis in ("reported", "unclassified") else "computed",
    }
    if bound is not None and bound != parsed.billing:
        made["parser_billing"] = parsed.billing
    if reported is not None and basis not in ("reported", "unclassified"):
        made["reported_cost"] = _given(reported)
    if price is not None:
        made["price_version"] = table.version  # whole: the loader refuses a longer one
        made["price_as_of"] = price.as_of  # the main model's entry's
        if len(set(dates.values())) > 1:  # models priced by entries of other dates: each's
            # A list, each model's name cut as the record keeps names: keyed by the cut name,
            # two models sharing its first characters would keep one date only. A cut name
            # carries its whole name's digest: two cut alike are told apart.
            made["price_as_of_by_model"] = [
                {"model": whole_name[:NAME_LIMIT], "as_of": as_of, **_digest(whole_name)}
                for whole_name, as_of in dates.items()
            ]
    return made


def _digest(whole: str) -> dict[str, str]:
    """The whole name of a model name cut to `NAME_LIMIT`, by its SHA-256 (none when uncut)."""
    if len(whole) <= NAME_LIMIT:
        return {}
    return {"model_sha256": hashlib.sha256(whole.encode("utf-8", "surrogatepass")).hexdigest()}


def _add(into: dict[str, Decimal], money: Any) -> None:
    if isinstance(money, Mapping) and isinstance(money.get("amount"), int | float):
        currency = str(money.get("currency"))
        value = Decimal(str(money["amount"]))
        if isinstance(money.get("exact"), str):  # the amount as reported, past a float's digits
            try:
                exact = Decimal(money["exact"])
            except ArithmeticError:
                exact = value
            value = exact if exact.is_finite() else value
        into[currency] = _sum(into.get(currency, Decimal(0)), value)


# The most digits a total is kept to exactly: more than any sum of amounts the parsers and the
# price table give needs (no larger than `LARGEST_EXPONENT`, or a count of 4300 digits at a
# rate of 1e308, and no digit past `SMALLEST_EXPONENT`). Past this (a record not made here, with an
# absurd exponent), the sum is rounded to these digits rather than made as long as the span.
EXACT_DIGITS = 20_000


def _sum(first: Decimal, second: Decimal) -> Decimal:
    """`first + second` exactly (the default context would round to 28 digits, cutting an exact
    reported amount), up to `EXACT_DIGITS` digits."""
    low = min(int(first.as_tuple().exponent), int(second.as_tuple().exponent))
    digits = max(first.adjusted(), second.adjusted()) - low + 2
    with localcontext() as context:
        context.prec = min(max(context.prec, digits), EXACT_DIGITS)
        context.Emax, context.Emin = MAX_EMAX, MIN_EMIN
        return first + second


def totals(records: Iterable[Mapping[str, Any] | None]) -> dict[str, dict[str, Decimal]]:
    """The money lines of a set of stays' records, by currency, never merged (SY-DEC-029 (2)):

    - `billed`: the `cost` of stays classified `api` (basis `reported` or `computed`);
    - `list_equivalent`: every priced stay's `list_equivalent` (what a budget is charged);
    - `unclassified`: reported costs whose billing is unknown, in neither line above.

    A stay with no record (None) adds nothing: it is not a stay of zero cost."""
    lines: dict[str, dict[str, Decimal]] = {"billed": {}, "list_equivalent": {}, "unclassified": {}}
    for usage in records:
        if not usage:
            continue
        cost = usage.get("cost") or {}
        basis = cost.get("basis") if isinstance(cost, Mapping) else None
        if usage.get("billing") == "api" and basis in ("reported", "computed"):
            _add(lines["billed"], cost)
        elif basis == "unclassified":
            _add(lines["unclassified"], cost)
        _add(lines["list_equivalent"], usage.get("list_equivalent"))
    return lines
