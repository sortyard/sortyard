"""Claude Code's usage (`claude -p --output-format json` or `stream-json`).

The CLI ends its output with one result object, a line of JSON:
`{"type":"result", ..., "duration_ms":..., "total_cost_usd":..., "usage":{"input_tokens":...,
"output_tokens":..., "cache_read_input_tokens":..., "cache_creation_input_tokens":...},
"modelUsage":{"<model>":{"inputTokens":..., "costUSD":...}, ...}}`. The last such line is read.

Fields: tokens from `usage` (input tokens there exclude cache reads and writes, as the record's
do); the model is the one of `modelUsage` with the most output tokens (a stay that used a second
model for small tasks is named for its main one, and its tokens summed: an open point);
`wall_seconds` from `duration_ms`; `total_cost_usd` is the reported cost. Billing: Claude Code
reports a cost whether it runs on an API key or a subscription and says nothing of which, so
billing is `unknown` (its cost is `unclassified` until a run binding says otherwise).
"""

from __future__ import annotations

from typing import Any

from sortyard.usage.parsers._json import count, money, objects
from sortyard.usage.ports import Money, ParsedUsage, UsageUnreadable

PROVIDER = "anthropic"


def _model(result: dict[str, Any]) -> str | None:
    models = result.get("modelUsage")
    if not isinstance(models, dict) or not models:
        return None

    def output(name: str) -> int:
        tokens = models[name].get("outputTokens") if isinstance(models[name], dict) else None
        return tokens if isinstance(tokens, int) else -1

    return str(max(models, key=output))


class ClaudeCodeParser:
    def parse(self, agent: str, stdout: str, exit_code: int) -> ParsedUsage | None:
        results = [found for found in objects(stdout) if found.get("type") == "result"]
        if not results:
            return None
        result = results[-1]
        usage = result.get("usage")
        if not isinstance(usage, dict):
            if "total_cost_usd" not in result:
                return None  # a result with no usage at all: nothing to read
            raise UsageUnreadable("the result object has a cost but no usage")
        cost = result.get("total_cost_usd")
        duration = result.get("duration_ms")
        seconds = (
            duration / 1000
            if isinstance(duration, int | float)
            and not isinstance(duration, bool)
            and duration >= 0
            else None
        )
        return ParsedUsage(
            provider=PROVIDER,
            model=_model(result),
            input_tokens=count(usage, "input_tokens"),
            output_tokens=count(usage, "output_tokens"),
            cache_read_tokens=count(usage, "cache_read_input_tokens", 0),
            cache_write_tokens=count(usage, "cache_creation_input_tokens", 0),
            wall_seconds=seconds,
            reported_cost=None if cost is None else Money(money(cost), "USD"),
            billing="unknown",
        )
