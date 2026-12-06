"""Claude Code's usage (`claude -p --output-format json` or `stream-json`).

The CLI ends its output with one result object, a line of JSON:
`{"type":"result", ..., "duration_ms":..., "total_cost_usd":..., "usage":{"input_tokens":...,
"output_tokens":..., "cache_read_input_tokens":..., "cache_creation_input_tokens":...},
"modelUsage":{"<model>":{"inputTokens":..., "costUSD":...}, ...}}`. The last such line is read.

Fields: tokens from `modelUsage` when it gives every model's counts, each model's share kept
apart (a stay that used a second model for small tasks has that model's tokens, priced at its
own price), and from `usage` otherwise, as when a model there gives a cost but no counts
(input tokens there exclude cache reads and writes, as the record's do; the `usage` object
counts the main model alone); the model named is the one with the most output
tokens; `wall_seconds` from `duration_ms` (a duration that is not a finite number is none);
`total_cost_usd` is the reported cost. Billing: Claude Code
reports a cost whether it runs on an API key or a subscription and says nothing of which, so
billing is `unknown` (its cost is `unclassified` until a run binding says otherwise).
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

from sortyard.usage.parsers._json import count, money, objects
from sortyard.usage.ports import ModelTokens, Money, ParsedUsage, UsageUnreadable

PROVIDER = "anthropic"


MODEL_FIELDS = (
    ("input_tokens", "inputTokens"),
    ("output_tokens", "outputTokens"),
    ("cache_read_tokens", "cacheReadInputTokens"),
    ("cache_write_tokens", "cacheCreationInputTokens"),
)


def _by_model(result: dict[str, Any]) -> tuple[ModelTokens, ...]:
    """Each model's tokens in `modelUsage`, the one with the most output tokens first; none
    when a model there gives no input or output count (only its cost, say): its tokens are
    not known, and zeros in their place would lose the counts `usage` gives."""
    models = result.get("modelUsage")
    if not isinstance(models, dict) or not models:
        return ()
    found = []
    for name, used in models.items():
        if not isinstance(used, dict):
            raise UsageUnreadable(f"the usage of model {str(name)[:80]!r} is not an object")
        if "inputTokens" not in used or "outputTokens" not in used:
            return ()
        counts = {mine: count(used, theirs, 0) for mine, theirs in MODEL_FIELDS}
        found.append(ModelTokens(model=str(name), **counts))
    return tuple(sorted(found, key=lambda each: -each.output_tokens))


def _seconds(duration: Any) -> float | None:
    if isinstance(duration, bool) or not isinstance(duration, int | float | Decimal):
        return None
    try:
        seconds = float(duration) / 1000
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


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
        counts = {
            "input_tokens": count(usage, "input_tokens"),
            "output_tokens": count(usage, "output_tokens"),
            "cache_read_tokens": count(usage, "cache_read_input_tokens", 0),
            "cache_write_tokens": count(usage, "cache_creation_input_tokens", 0),
        }
        models = _by_model(result)
        named = result.get("modelUsage")
        if models:
            counts = {mine: sum(getattr(m, mine) for m in models) for mine, _ in MODEL_FIELDS}
            model: str | None = models[0].model
        elif isinstance(named, dict) and len(named) == 1:  # sparse: still the model it names
            model = str(next(iter(named)))
        else:
            model = None
        return ParsedUsage(
            provider=PROVIDER,
            model=model,
            **counts,
            wall_seconds=_seconds(result.get("duration_ms")),
            reported_cost=None if cost is None else Money(money(cost), "USD"),
            billing="unknown",
            by_model=models,
        )
