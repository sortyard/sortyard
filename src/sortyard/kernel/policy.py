"""The decision policy: a small data file the decision step consults (HARNESS-V3 3.1).

`load` reads the rules (`decision_policy.toml`, shipped next to the state table, shows the
format) and refuses a file it cannot read in full. `Policy.decide` is the item workflow's
decision step: the first rule that matches the question answers it; when none does it returns
nothing, and the item's default, then the table's, apply. A rule may match a request's answer
(`request`) and its sender's role (`role`).
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from typing import Any

MATCH_KEYS = ("state", "cause", "outcome", "action", "request", "role")
_RULE_KEYS = frozenset({*MATCH_KEYS, "answer", "reverse"})


@dataclass(frozen=True)
class Policy:
    rules: tuple[Mapping[str, str], ...] = ()

    def decide(self, question: Mapping[str, Any]) -> dict[str, str] | None:
        request = question.get("request")
        request = request if isinstance(request, Mapping) else {}
        by = request.get("by")
        role = by.get("role") if isinstance(by, Mapping) else None
        asked = {**question, "request": request.get("answer"), "role": role}
        for rule in self.rules:
            if all(asked.get(key) == rule[key] for key in MATCH_KEYS if key in rule):
                return {"answer": rule["answer"], "reverse": rule["reverse"]}
        return None


def errors(text: str) -> list[str]:
    """Every broken rule of a policy's text: the file's shape, then each rule on its own."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return [f"the decision policy is not TOML: {error}"]
    rules = raw.get("rules", [])
    if raw.get("version") != 1 or set(raw) - {"version", "rules"} or not isinstance(rules, list):
        return ["a decision policy is {version = 1, rules = [...]}"]
    found: list[str] = []
    for rule in rules:
        if not isinstance(rule, Mapping) or set(rule) - _RULE_KEYS:
            found.append(f"a rule has only the keys {sorted(_RULE_KEYS)}: {rule!r}")
        elif not all(isinstance(value, str) and value.strip() for value in rule.values()):
            found.append(f"every value of a rule is a non-empty string: {rule!r}")
        elif not {"answer", "reverse"} <= set(rule):
            found.append(f"a rule gives an answer and how to reverse it: {rule!r}")
    return found


def load(text: str) -> Policy:
    """Load a decision policy from its TOML text, or raise `ValueError` (its first broken
    rule)."""
    found = errors(text)
    if found:
        raise ValueError(found[0])
    rules = tomllib.loads(text).get("rules", [])
    return Policy(tuple(dict(rule) for rule in rules))


def to_record(policy: Policy) -> dict[str, Any]:
    """The policy as plain JSON values: what an item pins and its decision step reads back."""
    return {"version": 1, "rules": [dict(rule) for rule in policy.rules]}


def from_record(record: Mapping[str, Any]) -> Policy:
    """A policy from `to_record`'s output. Nothing is checked: it was, when it was adopted."""
    return Policy(tuple(dict(rule) for rule in record["rules"]))


def shipped_text() -> str:
    """The text of the decision policy this package ships."""
    return resources.files("sortyard.kernel").joinpath("decision_policy.toml").read_text()


def shipped() -> Policy:
    """The policy this package ships."""
    return load(shipped_text())
