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


# The tests of what a review of a fix's diff held for a person, by file: all of a file (None), or
# those named. Listed here, so the files stay as they were for the table they were written on.
HELD_TESTS: dict[str, set[str] | None] = {
    "test_decision_answers.py": None,
    "test_refusal_after_findings_waive.py": None,
    "test_waive_held_review.py": None,
    "test_interrupted_fix_findings.py": {
        "test_a_fix_that_gave_a_result_carries_only_what_it_left_unresolved",
        "test_a_carried_data_loss_finding_stays_open_until_answered_or_closed",
    },
    "test_item_requests.py": {
        "test_the_requests_of_an_item_show_when_they_were_delivered_and_picked_up"
    },
    "test_lane_worker.py": {"test_a_plain_retry_that_reports_a_new_security_finding_is_held"},
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        named = HELD_TESTS.get(item.path.name, set())
        if isinstance(item, pytest.Function) and (named is None or item.originalname in named):
            item.fixturenames.insert(0, "held_table")


@pytest.fixture
def held_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """The table shipped before SY-DEC-049 stands in for the shipped one: items under way keep it,
    so what it does is still held. Every name a module of ours has for its text is replaced."""
    shipped = states.shipped_text
    for name, module in list(sys.modules.items()):
        ours = name.startswith(("sortyard.", "tests."))
        if ours and getattr(module, "shipped_text", None) is shipped:
            monkeypatch.setattr(module, "shipped_text", lambda: HELD_TEXT)
