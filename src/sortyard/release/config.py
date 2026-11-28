"""A product's release configuration: data, not code (SORTYARD-245, SY-DEC-020).

One TOML file per product, shipped in `products/<product>.toml` or given as a path:

  version = 1
  product = "walwarden"              # the release workflow's id is sortyard-release-<product>
  repository = "noncelogic/walwarden"
  branch = "main"                    # each merge here is a release candidate
  workflow = "deploy.yml"            # the workflow a release dispatches (workflow_dispatch)
  ref = "main"                       # the branch it is dispatched on (a branch or a tag)
  stage = "canary"                   # its input `stage`; the input `sha` is the candidate
  sites = ["web", "docs"]            # every site's image must be named by the run
  run-limit-seconds = 5400           # a run not finished by then fails the release
  turn-limit-seconds = 3600          # how long a release waits for the write turn
  poll-seconds = 20                  # how often a run and the turn are read
  walk-page = 100                    # optional: commits read back per walk step
  walk-cap = 1000                    # optional: commits read back at most, in all

Every key but `walk-page` and `walk-cap` is required and no other key is allowed: a file that
cannot be read in full is refused with `ConfigError`, which names what is wrong.
"""

from __future__ import annotations

import pathlib
import re
import tomllib
from dataclasses import asdict, dataclass
from typing import Any

PRODUCTS = pathlib.Path(__file__).parent / "products"
NAME = re.compile(r"[a-z][a-z0-9-]{0,40}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TEXTS = ("product", "repository", "branch", "workflow", "ref", "stage")
NUMBERS = ("run-limit-seconds", "turn-limit-seconds", "poll-seconds")
WALK_PAGE = 100
WALK_CAP = 1000
OPTIONAL = {"walk-page": WALK_PAGE, "walk-cap": WALK_CAP}


class ConfigError(ValueError):
    """A product release configuration that cannot be used."""


@dataclass(frozen=True)
class Product:
    """One product's release configuration. `to_dict` is what the workflow is started with."""

    product: str
    repository: str
    branch: str
    workflow: str
    ref: str
    stage: str
    sites: tuple[str, ...]
    run_limit_seconds: float
    turn_limit_seconds: float
    poll_seconds: float
    walk_page: int = WALK_PAGE
    walk_cap: int = WALK_CAP

    def to_dict(self) -> dict[str, Any]:
        found = asdict(self)
        found["sites"] = list(self.sites)
        return found

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Product:
        return cls(**{**raw, "sites": tuple(raw["sites"])})


def parse(text: str, where: str = "the configuration") -> Product:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{where}: {error}") from None
    keys = {"version", *TEXTS, "sites", *NUMBERS, *OPTIONAL}
    missing = sorted((keys - set(OPTIONAL)) - set(raw))
    if raw.get("version") != 1:
        raise ConfigError(f"{where}: version = 1 is required")
    if missing or set(raw) - keys:
        raise ConfigError(
            f"{where}: missing {missing}, unknown {sorted(set(raw) - keys)}; keys: {sorted(keys)}"
        )
    for key in TEXTS:
        if not isinstance(raw[key], str) or not raw[key]:
            raise ConfigError(f"{where}: {key} is a non-empty string")
    if not NAME.fullmatch(raw["product"]):
        raise ConfigError(f"{where}: product is lower-case letters, digits and dashes")
    if not REPOSITORY.fullmatch(raw["repository"]):
        raise ConfigError(f"{where}: repository is owner/name")
    sites = raw["sites"]
    if (
        not isinstance(sites, list)
        or not sites
        or not all(isinstance(site, str) and NAME.fullmatch(site) for site in sites)
        or len(set(sites)) != len(sites)
    ):
        raise ConfigError(f"{where}: sites is a list of distinct site names, at least one")
    numbers = {}
    for key in NUMBERS:
        value = raw[key]
        if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
            raise ConfigError(f"{where}: {key} is a positive number")
        numbers[key.replace("-", "_")] = float(value)
    walks = {key: raw.get(key, default) for key, default in OPTIONAL.items()}
    for key, value in walks.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"{where}: {key} is a positive whole number")
    if walks["walk-cap"] < walks["walk-page"]:
        raise ConfigError(f"{where}: walk-cap is at least walk-page")
    return Product(
        product=raw["product"],
        repository=raw["repository"],
        branch=raw["branch"],
        workflow=raw["workflow"],
        ref=raw["ref"],
        stage=raw["stage"],
        sites=tuple(sites),
        run_limit_seconds=numbers["run_limit_seconds"],
        turn_limit_seconds=numbers["turn_limit_seconds"],
        poll_seconds=numbers["poll_seconds"],
        walk_page=walks["walk-page"],
        walk_cap=walks["walk-cap"],
    )


def load_file(path: pathlib.Path) -> Product:
    try:
        text = path.read_text()
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror}") from None
    return parse(text, str(path))


def load(product: str) -> Product:
    """A shipped product configuration (`products/<product>.toml`), by name."""
    if not NAME.fullmatch(product):
        raise ConfigError(f"no shipped release configuration named {product!r}")
    found = load_file(PRODUCTS / f"{product}.toml")
    if found.product != product:
        raise ConfigError(f"products/{product}.toml names the product {found.product!r}")
    return found
