"""The strict fake usage parser (SY-DEC-029 (6).3), the contract tests' reference
implementation of `sortyard.usage.ports.UsageParser`.

It is built with the exact recorded output it may be given and what it answers for it (a
`ParsedUsage`, None, or `UsageUnreadable`). It fails the test (`pytest.fail`, an outcome no
`except Exception` in core can swallow as a broken parser) on any other output, on a call
with an argument of the wrong type, and, at construction, on an answer with a negative or
non-integer count or a missing field. So a core path that parses output it did not hand the
fake, or that turns None into zeros, fails.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from sortyard.usage.ports import TOKEN_FIELDS, ParsedUsage, UsageUnreadable

FIELDS = frozenset(field.name for field in dataclasses.fields(ParsedUsage))


class StrictUsageParser:
    def __init__(self, agent: str, output: bytes, answer: ParsedUsage | str | None) -> None:
        """`answer`: the usage, None (no usage), or a reason text: `UsageUnreadable(reason)`."""
        if isinstance(answer, ParsedUsage):
            given = dataclasses.asdict(answer)
            _check(set(given) == FIELDS, f"the answer omits {sorted(FIELDS - set(given))}")
            for name in TOKEN_FIELDS:
                count = given[name]
                _check(type(count) is int and count >= 0, f"{name} {count!r} is not a count")
        self.agent, self.output, self.answer = agent, output, answer
        self.calls: list[tuple[str, str, int]] = []

    def parse(self, agent: Any, stdout: Any, exit_code: Any) -> ParsedUsage | None:
        _check(type(agent) is str, f"agent is {type(agent).__name__}, not str")
        _check(type(stdout) is str, f"stdout is {type(stdout).__name__}, not str")
        _check(type(exit_code) is int, f"exit_code is {type(exit_code).__name__}, not int")
        _check(agent == self.agent, f"it parses {self.agent!r} output, not {agent!r}")
        _check(stdout.encode() == self.output, "it was handed output it was not built with")
        self.calls.append((agent, stdout, exit_code))
        if isinstance(self.answer, str):
            raise UsageUnreadable(self.answer)
        return self.answer


def _check(holds: bool, why: str) -> None:
    if not holds:
        pytest.fail(f"strict usage parser fake: {why}")
