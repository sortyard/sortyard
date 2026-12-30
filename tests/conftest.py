"""Session setup shared by every test process."""

from __future__ import annotations

import pytest

from tests import pg


def pytest_unconfigure(config: pytest.Config) -> None:
    """The process that started the run drops the run's migrated template database, after its
    parallel workers (if any) have ended (tests/pg.py)."""
    if pg.AVAILABLE and not hasattr(config, "workerinput"):
        pg.drop_template()
