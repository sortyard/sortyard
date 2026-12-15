"""Acceptance (sy-concierge-routine-stops-finding-047fa62dc46fded2; review finding of sortyard#369):
a flake signature whose pattern finds an output-dependent zero-width match matches.

- CASE 1: `(?=ConnectionResetError)` matches output containing `ConnectionResetError`, and not
  output without it.
- CASE 2: the same signature on empty output matches nothing.
- CASE 3: `a*` matches no output (not even `cat`, where it consumes an `a`);
  `^$|ConnectionResetError` matches nothing on `ok` and matches output containing
  `ConnectionResetError`. An empty alternative never masks a lookahead alternative.
"""

from __future__ import annotations

from typing import Any

import pytest

from sortyard import flakes

TEST = "tests/test_api.py::test_reconnects"
RESET = "E   ConnectionResetError: [Errno 104] Connection reset by peer\n"


def record(pattern: str) -> dict[str, Any]:
    return {"signatures": [{"test": TEST, "pattern": pattern, "evidence": "known"}]}


def test_case_1_lookahead_matches_where_its_text_is() -> None:
    held = record("(?=ConnectionResetError)")
    assert flakes.match(held, TEST, RESET) == held["signatures"][0]
    assert flakes.match(held, TEST, "AssertionError: 1 != 2\n") is None
    # The test id is still needed.
    assert flakes.match(held, "tests/test_other.py::test_x", RESET) is None


def test_case_2_lookahead_on_empty_output_matches_nothing() -> None:
    assert flakes.match(record("(?=ConnectionResetError)"), TEST, "") is None


@pytest.mark.parametrize("output", ["", "ok", "Timeout\n", RESET, "cat", "aaa"])
@pytest.mark.parametrize("pattern", ["a*", "(?:a*|x)", "x|a*", "(a*)"])
def test_case_3_a_pattern_matching_any_output_never_matches(pattern: str, output: str) -> None:
    # Not even where it consumes some of the output's text (`a*` on `cat`).
    assert flakes.match(record(pattern), TEST, output) is None


def test_case_3_empty_alternative_never_matches_alone() -> None:
    held = record("^$|ConnectionResetError")
    assert flakes.match(held, TEST, "ok") is None
    assert flakes.match(held, TEST, "") is None
    assert flakes.match(held, TEST, RESET) == held["signatures"][0]


@pytest.mark.parametrize(
    "pattern",
    [
        "^$|(?=ConnectionResetError)",
        "(?=ConnectionResetError)|^$",
        "(?:^$|(?=ConnectionResetError))",
        "a*|(?=ConnectionResetError)",
    ],
)
@pytest.mark.parametrize("output", ["ConnectionResetError", RESET])
def test_an_empty_alternative_does_not_mask_a_lookahead(pattern: str, output: str) -> None:
    held = record(pattern)
    assert flakes.match(held, TEST, output) == held["signatures"][0]
    assert flakes.match(held, TEST, "") is None
    assert flakes.match(held, TEST, "ok") is None
