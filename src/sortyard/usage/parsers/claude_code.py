"""Claude Code's usage (`claude -p --output-format json` or `stream-json`).

The CLI ends its output with one result object, a line of JSON:
`{"type":"result", ..., "duration_ms":..., "total_cost_usd":..., "usage":{"input_tokens":...,
"output_tokens":..., "cache_read_input_tokens":..., "cache_creation_input_tokens":...},
"modelUsage":{"<model>":{"inputTokens":..., "costUSD":...}, ...}}`. The last such line is read.

Fields: tokens from `modelUsage`, each model's share kept apart (a stay that used a second
model for small tasks has that model's tokens, priced at its own price), read even when `usage`
is absent; `usage` counts the main model alone (input tokens there exclude cache reads and
writes, as the record's do), so when one model in `modelUsage` gives a cost but no counts, it
takes `usage`'s counts and the other models keep theirs; when more give none, the tokens are
`usage`'s alone; the model named is the one with the most output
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


def _by_model(result: dict[str, Any]) -> tuple[list[ModelTokens], list[str]]:
    """Each model's tokens in `modelUsage` that gives its input and output counts, and the
    names of those that do not (only a cost, say): their tokens are not there."""
    models = result.get("modelUsage")
    if not isinstance(models, dict):
        return [], []
    found, lacking = [], []
    for name, used in models.items():
        if not isinstance(used, dict):
            raise UsageUnreadable(f"the usage of model {str(name)[:80]!r} is not an object")
        if "inputTokens" not in used or "outputTokens" not in used:
            lacking.append(str(name))
            continue
        counts = {mine: count(used, theirs, 0) for mine, theirs in MODEL_FIELDS}
        found.append(ModelTokens(model=str(name), **counts))
    return found, lacking


def _aggregate(usage: dict[str, Any]) -> dict[str, int]:
    return {
        "input_tokens": count(usage, "input_tokens"),
        "output_tokens": count(usage, "output_tokens"),
        "cache_read_tokens": count(usage, "cache_read_input_tokens", 0),
        "cache_write_tokens": count(usage, "cache_creation_input_tokens", 0),
    }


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
        cost = result.get("total_cost_usd")
        found, lacking = _by_model(result)
        aggregate: dict[str, int] | None = None
        if not found or lacking:  # `usage` is read only when modelUsage leaves tokens out
            if not isinstance(usage, dict):
                if "total_cost_usd" not in result and not found:
                    return None  # a result with no usage at all: nothing to read
                raise UsageUnreadable("the result object has no usage for the tokens it costs")
            aggregate = _aggregate(usage)
        if found and len(lacking) == 1 and aggregate is not None:
            # `usage` counts the main model: the one model modelUsage gives no counts for
            found = [*found, ModelTokens(model=lacking[0], **aggregate)]
        elif lacking:
            found = []
        models = tuple(sorted(found, key=lambda each: -each.output_tokens))
        model: str | None
        if models:
            counts = {mine: sum(getattr(m, mine) for m in models) for mine, _ in MODEL_FIELDS}
            model = models[0].model
        else:
            assert aggregate is not None
            counts = aggregate
            model = lacking[0] if len(lacking) == 1 else None  # sparse: still the model named
        return ParsedUsage(
            provider=PROVIDER,
            model=model,
            **counts,
            wall_seconds=_seconds(result.get("duration_ms")),
            reported_cost=None if cost is None else Money(money(cost), "USD"),
            billing="unknown",
            by_model=models,
        )
