"""Codex's usage (`codex exec --json`).

Two shapes are read:

- current (`thread.started`, `turn.completed`, ...): each `{"type":"turn.completed","usage":
  {"input_tokens":..., "cached_input_tokens":..., "output_tokens":...}}` is the thread's
  running total at that turn's end (0.172.0 fills it from its cumulative token usage), so the
  last completed turn's is the stay's: summing them would count each earlier turn again. The
  worker keeps only the end of a long output: the turns are all there only when
  `thread.started`, Codex's first event, is. Turns without it are a cut
  output, whose usage may be a part of the stay's: unreadable, not recorded as the whole,
  as is a stay where some completed turns give usage and others none, and one where a turn
  failed (`turn.failed`) or was started (`turn.started`) and never completed: that turn's
  tokens were used but are in no `turn.completed`;
- earlier (`{"id":..., "msg":{"type":"token_count","info":{"total_token_usage":{...}}}}`): the
  running total, of which the last is read, when the last task event is `task_complete`: a
  command killed before it (no `task_complete`, or a `task_started` after the last one) used
  tokens its last token count does not hold, so that count is unreadable, not the stay's total,
  as it is when the last task completed without a token count of its own (a `task_started`
  after the last count): that count is an earlier task's, not the whole stay's.

OpenAI counts cached input inside `input_tokens`: the record's input tokens are the uncached
part, and the cached part is `cache_read_tokens`. `cache_write_input_tokens` (0.172.0 writes it
in `turn.completed`) is `cache_write_tokens`, taken out of `input_tokens` as cached input is
when it fits there (kept apart otherwise). A usage object of all zeros is
Codex's default when it has no token usage data: it is no usage, not a stay of zero tokens;
a stay where some turns give it and others measured usage is unreadable, as a stay where some
turns give no usage is. Codex writes no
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


def _split(counts: list[int]) -> list[int] | None:
    """One usage object's counts as the record's (uncached input, cached, written, output);
    None for Codex's default object of all zeros (no token usage data, not zero tokens).
    Whether the cache writes fit inside the uncached input is decided on the object read."""
    input_tokens, cached, written, output = counts
    if not any(counts):
        return None
    if cached > input_tokens:
        raise UsageUnreadable("more cached input tokens than input tokens")
    uncached = input_tokens - cached
    if written <= uncached:
        uncached -= written
    return [uncached, cached, written, output]


def _parsed(split: list[int], model: str | None) -> ParsedUsage:
    uncached, cached, written, output = split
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
        started = sum(1 for e in events if e.get("type") == "turn.started")
        unfinished = any(e.get("type") == "turn.failed" for e in events) or started > len(completed)
        if turns and unfinished:
            raise UsageUnreadable(
                "a turn failed or never completed: the completed turns' sum is not the stay's"
            )
        if turns and not any(e.get("type") == "thread.started" for e in events):
            raise UsageUnreadable(
                "the output was cut before its first turn: not every turn is there"
            )
        if turns:
            splits = [_split(_counts(turn["usage"])) for turn in turns]
            measured = [split for split in splits if split is not None]
            if not measured:
                return None  # every turn gave Codex's default usage: no token usage data
            if len(measured) != len(splits):
                raise UsageUnreadable(
                    "a completed turn has Codex's default usage (no data): the measured "
                    "turns' sum is not the stay's"
                )
            # Each turn's usage is the thread's running total (0.172.0 fills it from the
            # cumulative token usage): the last turn's is the stay's, never a sum of them.
            return _parsed(measured[-1], model)
        msgs = [e["msg"] for e in events if isinstance(e.get("msg"), dict)]
        counts = [msg for msg in msgs if msg.get("type") == "token_count"]
        if not counts:
            return None
        tasks = [
            msg["type"] for msg in msgs if msg.get("type") in ("task_started", "task_complete")
        ]
        if not tasks or tasks[-1] != "task_complete":
            if counts[-1].get("info") is None:
                return None  # a token count before any turn: nothing used yet
            raise UsageUnreadable(
                "the task never completed: its last token count is not the stay's total"
            )
        info = counts[-1].get("info")
        if info is None:
            return None  # a token count before any turn: nothing used yet
        last_count = max(i for i, msg in enumerate(msgs) if msg.get("type") == "token_count")
        last_start = max(
            (i for i, msg in enumerate(msgs) if msg.get("type") == "task_started"), default=-1
        )
        if last_start > last_count:
            raise UsageUnreadable(
                "the last task gave no token count: the earlier task's total is not the stay's"
            )
        total = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(total, dict):
            raise UsageUnreadable("the token count has no total usage")
        split = _split(_counts(total))
        return None if split is None else _parsed(split, model)
