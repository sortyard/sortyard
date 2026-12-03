"""Session setup shared by every test process."""

from __future__ import annotations

import pytest

from tests import pg


def pytest_configure(config: pytest.Config) -> None:
    """The migrated template database is made once, by the process that starts the run, before
    any parallel worker starts: otherwise each worker's first database test migrates its own
    copy at the same time as the others (I103)."""
    if pg.AVAILABLE and not hasattr(config, "workerinput"):
        pg.template()
