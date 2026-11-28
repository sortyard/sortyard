"""A product's release contract: what the prober asserts about each of its sites.

A contract is data, one TOML file per product in `contracts/` (`walwarden.toml` is the first
and shows the format). Each site names its live URL and its checks; a check is one path, the
status it must answer and what its answer must hold. A site may name where it serves the
commit it was built from (`[site.commit]`); a site that does not cannot pass a probe that names
a candidate commit.

The loader refuses what would let a probe evaluate less than it seems to: an unknown key (a
misspelt `contians` would otherwise check nothing), a site without checks, a commit pattern
without exactly one group.
"""

from __future__ import annotations

import pathlib
import re
import tomllib
from dataclasses import dataclass
from importlib import resources
from typing import Any

# When a check applies: at every target, only at the live URLs, or only at a base-URL override
# (a Container Apps origin, where the edge headers are absent and the health route is open).
WHEN = ("always", "live", "override")
_NAME = re.compile(r"[a-z][a-z0-9-]*")
_CONTRACT_KEYS = {"product", "source", "site"}
_SITE_KEYS = {"name", "app", "live", "commit", "check"}
_COMMIT_KEYS = {"path", "pattern", "length"}
_CHECK_KEYS = {
    "path",
    "when",
    "status",
    "contains",
    "lines_in_order",
    "headers_present",
    "headers_equal",
}


class ContractError(ValueError):
    """The contract cannot be used: nothing is probed with it."""


@dataclass(frozen=True)
class Check:
    path: str
    status: int
    when: str = "always"
    # Substrings the body must hold, each one assertion.
    contains: tuple[str, ...] = ()
    # Lines the body must hold in this order, not necessarily next to each other; lines are
    # trimmed, blank ones dropped and compared without case. Each one assertion.
    lines_in_order: tuple[str, ...] = ()
    # Headers that must be there with a value, and headers whose value must equal (no case).
    headers_present: tuple[str, ...] = ()
    headers_equal: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class CommitSource:
    """Where a site serves its commit: the first group of `pattern` in the body at `path`,
    which holds at least the first `length` characters of the full sha."""

    path: str
    pattern: re.Pattern[str]
    length: int


@dataclass(frozen=True)
class Site:
    name: str
    live: str
    checks: tuple[Check, ...]
    commit: CommitSource | None = None
    app: str = ""


@dataclass(frozen=True)
class Contract:
    product: str
    source: str
    sites: tuple[Site, ...]

    def site(self, name: str) -> Site:
        for site in self.sites:
            if site.name == name:
                return site
        names = ", ".join(site.name for site in self.sites)
        raise ContractError(f"{self.product} has no site {name!r} (it has {names})")


def _table(raw: Any, keys: set[str], where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContractError(f"{where}: expected a table")
    unknown = sorted(set(raw) - keys)
    if unknown:
        raise ContractError(f"{where}: unknown keys {unknown}")
    return raw


def _text(raw: dict[str, Any], key: str, where: str, default: str | None = None) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str) or not value:
        raise ContractError(f"{where}: {key} must be a non-empty string")
    return value


def _strings(raw: dict[str, Any], key: str, where: str) -> tuple[str, ...]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ContractError(f"{where}: {key} must be a list of non-empty strings")
    return tuple(value)


def _path(raw: dict[str, Any], where: str) -> str:
    path = _text(raw, "path", where)
    if not path.startswith("/"):
        raise ContractError(f"{where}: path must start with /")
    return path


def _url(value: str, where: str) -> str:
    if not re.fullmatch(r"https?://[^/\s?#]+", value.rstrip("/")):
        raise ContractError(f"{where}: {value!r} is not an http(s) origin")
    return value.rstrip("/")


def _check(raw: Any, where: str) -> Check:
    table = _table(raw, _CHECK_KEYS, where)
    status = table.get("status")
    if not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
        raise ContractError(f"{where}: status must be an HTTP status")
    when = table.get("when", "always")
    if when not in WHEN:
        raise ContractError(f"{where}: when must be one of {WHEN}")
    lines = table.get("lines_in_order", "")
    if not isinstance(lines, str):
        raise ContractError(f"{where}: lines_in_order must be a string of lines")
    equal = table.get("headers_equal", {})
    if not isinstance(equal, dict) or not all(isinstance(v, str) and v for v in equal.values()):
        raise ContractError(f"{where}: headers_equal must map header names to values")
    return Check(
        path=_path(table, where),
        status=status,
        when=when,
        contains=_strings(table, "contains", where),
        lines_in_order=tuple(line.strip() for line in lines.splitlines() if line.strip()),
        headers_present=tuple(h.lower() for h in _strings(table, "headers_present", where)),
        headers_equal=tuple((k.lower(), v) for k, v in sorted(equal.items())),
    )


def _commit(raw: Any, where: str) -> CommitSource:
    table = _table(raw, _COMMIT_KEYS, where)
    try:
        pattern = re.compile(_text(table, "pattern", where))
    except re.error as error:
        raise ContractError(f"{where}: pattern does not compile: {error}") from None
    if pattern.groups != 1:
        raise ContractError(f"{where}: pattern must have exactly one group, the commit")
    length = table.get("length")
    if not isinstance(length, int) or isinstance(length, bool) or not 7 <= length <= 40:
        raise ContractError(f"{where}: length must be between 7 and 40")
    return CommitSource(path=_path(table, where), pattern=pattern, length=length)


def _site(raw: Any, where: str) -> Site:
    table = _table(raw, _SITE_KEYS, where)
    name = _text(table, "name", where)
    if not _NAME.fullmatch(name):
        raise ContractError(f"{where}: site name {name!r} is not a lowercase name")
    where = f"{where} ({name})"
    checks = table.get("check", [])
    if not isinstance(checks, list) or not checks:
        raise ContractError(f"{where}: a site needs at least one check")
    return Site(
        name=name,
        live=_url(_text(table, "live", where), where),
        checks=tuple(_check(c, f"{where} check {i + 1}") for i, c in enumerate(checks)),
        commit=_commit(table["commit"], f"{where} commit") if "commit" in table else None,
        app=_text(table, "app", where, default=name),
    )


def parse(text: str, where: str = "contract") -> Contract:
    """A contract from its TOML text."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ContractError(f"{where}: not TOML: {error}") from None
    table = _table(raw, _CONTRACT_KEYS, where)
    product = _text(table, "product", where)
    if not _NAME.fullmatch(product):
        raise ContractError(f"{where}: product {product!r} is not a lowercase name")
    sites = table.get("site", [])
    if not isinstance(sites, list) or not sites:
        raise ContractError(f"{where}: a contract needs at least one site")
    parsed = tuple(_site(s, f"{where} site {i + 1}") for i, s in enumerate(sites))
    names = [site.name for site in parsed]
    if len(set(names)) != len(names):
        raise ContractError(f"{where}: site names repeat: {names}")
    return Contract(product=product, source=_text(table, "source", where), sites=parsed)


def load_file(path: pathlib.Path) -> Contract:
    try:
        text = path.read_text()
    except OSError as error:
        raise ContractError(f"{path}: cannot be read ({type(error).__name__})") from None
    return parse(text, str(path))


def shipped() -> list[str]:
    """The products whose contracts ship with the package."""
    folder = resources.files("sortyard.release") / "contracts"
    return sorted(
        p.name.removesuffix(".toml") for p in folder.iterdir() if p.name.endswith(".toml")
    )


def load(product: str) -> Contract:
    """The shipped contract of `product`."""
    if product not in shipped():
        raise ContractError(f"no contract for product {product!r} (shipped: {shipped()})")
    file = resources.files("sortyard.release") / "contracts" / f"{product}.toml"
    contract = parse(file.read_text(), f"contracts/{product}.toml")
    if contract.product != product:
        raise ContractError(f"contracts/{product}.toml declares product {contract.product!r}")
    return contract
