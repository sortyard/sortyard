"""Session setup shared by every test process."""

from __future__ import annotations

import sys

import pytest

from sortyard.kernel import states
from tests import pg
from tests.old_tables import HELD_TEXT


def pytest_unconfigure(config: pytest.Config) -> None:
    """The process that started the run drops the run's migrated template database, after its
    parallel workers (if any) have ended (tests/pg.py)."""
    if pg.AVAILABLE and not hasattr(config, "workerinput"):
        pg.drop_template()


@pytest.fixture
def held_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """The table shipped before SY-DEC-049 stands in for the shipped one: items under way keep it,
    so what it does is still held. Every name a module of ours has for its text is replaced."""
    shipped = states.shipped_text
    for name, module in list(sys.modules.items()):
        ours = name.startswith(("sortyard.", "tests."))
        if ours and getattr(module, "shipped_text", None) is shipped:
            monkeypatch.setattr(module, "shipped_text", lambda: HELD_TEXT)
