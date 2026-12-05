"""Codex's usage (`codex exec --json`).

Two shapes are read:

- current (`thread.started`, `turn.completed`, ...): each `{"type":"turn.completed","usage":
  {"input_tokens":..., "cached_input_tokens":..., "output_tokens":...}}` is one turn's usage,
  and the turns are summed;
- earlier (`{"id":..., "msg":{"type":"token_count","info":{"total_token_usage":{...}}}}`): the
  running total, of which the last is read.

OpenAI counts cached input inside `input_tokens`: the record's input tokens are the uncached
part, and the cached part is `cache_read_tokens`. Codex writes no cache-write count (zero), no
model in these events (None: the worker names the launcher's choice) and no cost; billing is
`unknown`, since nothing in the output says whether it ran on an API key or a ChatGPT plan.
"""

from __future__ import annotations

from typing import Any

from sortyard.usage.parsers._json import count, objects
from sortyard.usage.ports import ParsedUsage, UsageUnreadable

PROVIDER = "openai"


def _parsed(input_tokens: int, cached: int, output: int, model: str | None) -> ParsedUsage:
    if cached > input_tokens:
        raise UsageUnreadable("more cached input tokens than input tokens")
    return ParsedUsage(
        provider=PROVIDER,
        model=model,
        input_tokens=input_tokens - cached,
        output_tokens=output,
        cache_read_tokens=cached,
        cache_write_tokens=0,
        wall_seconds=None,
        reported_cost=None,
        billing="unknown",
    )


class CodexParser:
    def parse(self, agent: str, stdout: str, exit_code: int) -> ParsedUsage | None:
        events = list(objects(stdout))
        model = next(
            (str(e["model"]) for e in events if isinstance(e.get("model"), str) and e["model"]),
            None,
        )
        turns = [e for e in events if e.get("type") == "turn.completed" and "usage" in e]
        if turns:
            totals = [0, 0, 0]
            for turn in turns:
                usage: Any = turn["usage"]
                if not isinstance(usage, dict):
                    raise UsageUnreadable("a turn's usage is not an object")
                totals[0] += count(usage, "input_tokens")
                totals[1] += count(usage, "cached_input_tokens", 0)
                totals[2] += count(usage, "output_tokens")
            return _parsed(totals[0], totals[1], totals[2], model)
        counts = [
            e["msg"]
            for e in events
            if isinstance(e.get("msg"), dict) and e["msg"].get("type") == "token_count"
        ]
        if not counts:
            return None
        info = counts[-1].get("info")
        if info is None:
            return None  # a token count before any turn: nothing used yet
        total = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(total, dict):
            raise UsageUnreadable("the token count has no total usage")
        return _parsed(
            count(total, "input_tokens"),
            count(total, "cached_input_tokens", 0),
            count(total, "output_tokens"),
            model,
        )
