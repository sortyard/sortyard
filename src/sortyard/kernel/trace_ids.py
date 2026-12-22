"""The ids of an item's trace, and the worker's `stats` contract (owner intent I123, traces).

Every id is derived, so nothing about a trace is held anywhere: the trace from the workspace and
the item (the first 16 bytes of a SHA-256), a span from the item and what it stands for (a stay's
sequence, a Job's dispatch, the workflow). The kernel (`sortyard.lane.traces`, the brief in
`sortyard.lane.worker`), getItem and the worker all compute them here. `STATS` is the worker
result's optional `stats`: what the agent command reported of its run, whole numbers by name;
`MODELS` is the one other field it may hold, the names of the models the run used.
The sender is `sortyard.telemetry`, outside the kernel.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

# The classes of an agent's shell commands (sortyard-worker's estate-agent maps each command to
# one): the whole test suite, named test files, git, a build or install, a linter or type check,
# anything else.
COMMAND_CLASSES = ("pytest_all", "pytest_files", "git", "build", "lint", "other")
# The worker result's `stats` (an agent's own report of its run): each a whole number from 0 to
# STAT_MAX. Anything else the agent writes is dropped, by the worker and again by the kernel.
STATS = (
    "turns",
    "tool_calls",
    "compactions",
    "peak_context_tokens",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "duration_ms",
    "agent_seconds",
    "max_turns",
    "max_tool_calls",
    # What the agent's shell commands were, by a fixed class the worker maps each command to
    # (never its text): how many of each, the seconds each class took, and how many ended in a
    # non-zero exit (lead direction 2026-12-08, I123: the Harness² data per job class; the red
    # whole-suite runs a fixer saw).
    *(f"cmd_{kind}_{what}" for kind in COMMAND_CLASSES for what in ("calls", "seconds", "failed")),
)
STAT_MAX = 10**12
# The models the run's messages named: a list of names, at most MODELS_LIMIT bytes as JSON. The
# worker keeps it in its result, which the Job's log shows; the traces read numbers only.
MODELS = "models"
MODELS_LIMIT = 512


def clean_stats(raw: Any) -> dict[str, int]:
    """The `STATS` fields of `raw` that are whole numbers from 0 to `STAT_MAX`; nothing else."""
    if not isinstance(raw, Mapping):
        return {}
    return {
        key: value for key in STATS if type(value := raw.get(key)) is int and 0 <= value <= STAT_MAX
    }


def clean_models(raw: Any) -> list[str]:
    """The model names in `raw`'s `MODELS`, distinct and sorted; none when it is not a list of
    names within `MODELS_LIMIT`. The names are not checked against any known model."""
    names = raw.get(MODELS) if isinstance(raw, Mapping) else None
    if not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
        return []
    names = sorted(set(names))
    return names if len(json.dumps(names)) <= MODELS_LIMIT else []


def _digest(*parts: str) -> bytes:
    """One digest of `parts`, each length-prefixed, so no two part lists give one input."""
    return hashlib.sha256("".join(f"{len(p)}:{p}" for p in parts).encode()).digest()


def trace_id(workspace: str, item: str) -> str:
    """The item's trace: 32 hex digits, the same in every process (never all zero)."""
    found = _digest("sortyard.trace", workspace, item)[:16].hex()
    return found if found.strip("0") else "0" * 31 + "1"


def span_id(workspace: str, item: str, *what: str | int) -> str:
    """A span of the item's trace: 16 hex digits fixed by what it stands for (never all zero)."""
    found = _digest("sortyard.span", workspace, item, *map(str, what))[:8].hex()
    return found if found.strip("0") else "0" * 15 + "1"
