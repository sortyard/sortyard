"""The price table (SY-DEC-029 (1).3): `prices.toml`, a data file, loaded and checked.

A model is matched by its name exactly, or by a name that extends an entry's by a dated suffix
(`claude-sonnet-4-5-20250929` is priced as `claude-sonnet-4-5`). Prices are per million tokens
and computed in `Decimal`, exactly: a rate's digits are all in the charge.
"""

from __future__ import annotations

import pathlib
import re
import tomllib
from dataclasses import dataclass
from decimal import MAX_EMAX, MIN_EMIN, Decimal, InvalidOperation, localcontext
from typing import Any

from sortyard.usage.ports import SMALLEST_EXPONENT, exponent

PRICES = pathlib.Path(__file__).with_name("prices.toml")
RATES = ("input", "output", "cache_read", "cache_write")
# The most characters a version or an entry's `as_of` holds: a priced record keeps each whole
# (`price_version`, `price_as_of`), so a longer one is refused here rather than cut there, where
# two tables differing past the cut would name one version with different charges.
LABEL_LIMIT = 80
# The digits a charge is computed to: more than any count JSON gives (4300 digits) times a rate
# this loader accepts (at most 1e308, digits to `SMALLEST_EXPONENT`) holds, so it is exact.
CHARGE_DIGITS = 40_000
LARGEST_RATE = Decimal("1e308")
_DATED = re.compile(r"-(\d{8}|\d{4}-\d{2}-\d{2}|latest)$")


class PriceTableError(ValueError):
    """The price file is not a table this loader accepts."""


@dataclass(frozen=True)
class Price:
    provider: str
    model: str
    input: Decimal
    output: Decimal
    cache_read: Decimal
    cache_write: Decimal
    currency: str
    as_of: str
    source: str

    def cost(self, input: int, output: int, cache_read: int, cache_write: int) -> Decimal:
        """The tokens at this price, exactly (the default context would round to 28 digits)."""
        with localcontext() as context:
            context.prec = CHARGE_DIGITS
            context.Emax, context.Emin = MAX_EMAX, MIN_EMIN
            total = (
                input * self.input
                + output * self.output
                + cache_read * self.cache_read
                + cache_write * self.cache_write
            )
            return total.scaleb(-6)  # per million tokens


@dataclass(frozen=True)
class PriceTable:
    version: str
    prices: tuple[Price, ...]

    def price(self, provider: str, model: str | None) -> Price | None:
        """The entry for (provider, model), or None when the table has no price for it."""
        if not model:
            return None
        names = [model, _DATED.sub("", model)]
        for name in names:
            for entry in self.prices:
                if entry.provider == provider and entry.model == name:
                    return entry
        return None


def _rate(entry: dict[str, Any], name: str) -> Decimal:
    try:
        rate = Decimal(str(entry[name]))
    except (KeyError, InvalidOperation) as error:
        raise PriceTableError(f"price entry {entry.get('model')!r}: {name} is no rate") from error
    if not rate.is_finite() or rate < 0:
        raise PriceTableError(f"price entry {entry.get('model')!r}: {name} is negative")
    if rate > LARGEST_RATE or (rate and exponent(rate) < SMALLEST_EXPONENT):
        raise PriceTableError(f"price entry {entry.get('model')!r}: {name} has too many digits")
    return rate


def _plain(value: str) -> bool:
    """Whether `value` is a string jsonb takes: no NUL and no lone surrogate (TOML's escapes
    give both), so a table's strings, copied into a usage record, never make it unwritable."""
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def parse_table(text: str) -> PriceTable:
    """The table in `text`; `PriceTableError` when it is not one."""
    try:
        data = tomllib.loads(text, parse_float=Decimal)  # a rate's digits, not a float's
    except tomllib.TOMLDecodeError as error:
        raise PriceTableError(str(error)) from error
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise PriceTableError("the price file has no version")
    if not _plain(version):
        raise PriceTableError("the price file's version holds NUL or a lone surrogate")
    if len(version) > LABEL_LIMIT:
        raise PriceTableError(f"the price file's version is longer than {LABEL_LIMIT} characters")
    prices: list[Price] = []
    for entry in data.get("price", []):
        for name in ("provider", "model", "currency", "as_of", "source"):
            value = entry.get(name)
            if not isinstance(value, str) or not value.strip():
                raise PriceTableError(f"price entry {entry.get('model')!r} has no {name}")
            if not _plain(value):
                raise PriceTableError(
                    f"price entry {entry.get('model')!r}: {name} holds NUL or a lone surrogate"
                )
        if len(entry["as_of"]) > LABEL_LIMIT:
            raise PriceTableError(
                f"price entry {entry.get('model')!r}: as_of is longer than {LABEL_LIMIT} characters"
            )
        prices.append(
            Price(
                provider=entry["provider"],
                model=entry["model"],
                input=_rate(entry, "input"),
                output=_rate(entry, "output"),
                cache_read=_rate(entry, "cache_read"),
                cache_write=_rate(entry, "cache_write"),
                currency=entry["currency"],
                as_of=entry["as_of"],
                source=entry["source"],
            )
        )
    keys = [(price.provider, price.model) for price in prices]
    if len(set(keys)) != len(keys):
        raise PriceTableError("the price file has two entries for one (provider, model)")
    return PriceTable(version=version, prices=tuple(prices))


def load(path: pathlib.Path = PRICES) -> PriceTable:
    """The price table at `path` (the shipped `prices.toml` by default)."""
    return parse_table(path.read_text())
