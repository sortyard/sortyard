"""Codex's usage (`codex exec --json`).

Two shapes are read:

- current (`thread.started`, `turn.completed`, ...): each `{"type":"turn.completed","usage":
  {"input_tokens":..., "cached_input_tokens":..., "output_tokens":...}}` is one turn's usage,
  and the turns are summed. The worker keeps only the end of a long output: the turns are all
  there only when `thread.started`, Codex's first event, is. Turns without it are a cut
  output, whose sum would be a part of the stay's usage: unreadable, not recorded as the whole,
  as is a stay where some completed turns give usage and others none;
- earlier (`{"id":..., "msg":{"type":"token_count","info":{"total_token_usage":{...}}}}`): the
  running total, of which the last is read.

OpenAI counts cached input inside `input_tokens`: the record's input tokens are the uncached
part, and the cached part is `cache_read_tokens`. `cache_write_input_tokens` (0.172.0 writes it
in `turn.completed`) is `cache_write_tokens`, taken out of `input_tokens` as cached input is
when it fits there (kept apart otherwise). A usage object of all zeros is Codex's default when
it has no token usage data: it is no usage, not a stay of zero tokens. Codex writes no
model in these events (None: the worker names the launcher's choice) and no cost; billing is
`unknown`, since nothing in the output says whether it ran on an API key or a ChatGPT plan.
"""

from __future__ import annotations

from typing import Any

from sortyard.usage.parsers._json import count, objects
from sortyard.usage.ports import ParsedUsage, UsageUnreadable

PROVIDER = "openai"


COUNTS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")


def _counts(usage: Any) -> list[int]:
    if not isinstance(usage, dict):
        raise UsageUnreadable("a usage is not an object")
    return [
        count(usage, name, None if name in ("input_tokens", "output_tokens") else 0)
        for name in COUNTS
    ]


def _parsed(totals: list[int], model: str | None) -> ParsedUsage | None:
    input_tokens, cached, written, output = totals
    if not any(totals):
        return None  # Codex's default usage object: it had no token usage data
    if cached > input_tokens:
        raise UsageUnreadable("more cached input tokens than input tokens")
    uncached = input_tokens - cached
    if written <= uncached:
        uncached -= written
    return ParsedUsage(
        provider=PROVIDER,
        model=model,
        input_tokens=uncached,
        output_tokens=output,
        cache_read_tokens=cached,
        cache_write_tokens=written,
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
        completed = [e for e in events if e.get("type") == "turn.completed"]
        turns = [e for e in completed if "usage" in e]
        if turns and len(turns) != len(completed):
            raise UsageUnreadable(
                "a completed turn has no usage: the other turns' sum is not the stay's"
            )
        if turns and not any(e.get("type") == "thread.started" for e in events):
            raise UsageUnreadable(
                "the output was cut before its first turn: not every turn is there"
            )
        if turns:
            totals = [0, 0, 0, 0]
            for turn in turns:
                totals = [a + b for a, b in zip(totals, _counts(turn["usage"]), strict=True)]
            return _parsed(totals, model)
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
        return _parsed(_counts(total), model)
