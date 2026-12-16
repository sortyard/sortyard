"""CI's Typecheck and Lint steps run the dev extra's tools (sy-pin-ci-type-and-lint-tools).

`pip install -e '.[dev]'` is CI's install step; the dev extra in pyproject.toml must name mypy and
ruff each with one exact `==` version, so the same code gets the same Typecheck and Lint result
until a pull request changes the pin.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"

_EXACT = re.compile(r"^(?P<name>[A-Za-z0-9_.-]+)\s*==\s*(?P<version>[0-9][0-9A-Za-z.]*)$")


def _dev_requirements() -> list[str]:
    with PYPROJECT.open("rb") as handle:
        data = tomllib.load(handle)
    dev = data["project"]["optional-dependencies"]["dev"]
    assert isinstance(dev, list)
    return [str(entry) for entry in dev]


def _entries_for(tool: str) -> list[str]:
    name = re.compile(rf"^{re.escape(tool)}(?![A-Za-z0-9_.-])", re.IGNORECASE)
    return [entry.strip() for entry in _dev_requirements() if name.match(entry.strip())]


def test_dev_extra_pins_mypy_and_ruff_exactly() -> None:
    for tool in ("mypy", "ruff"):
        entries = _entries_for(tool)
        assert len(entries) == 1, f"the dev extra names {tool} {len(entries)} times: {entries}"
        match = _EXACT.match(entries[0])
        assert match is not None, f"{tool} is not pinned to one exact == version: {entries[0]!r}"
        assert match.group("name").lower() == tool
