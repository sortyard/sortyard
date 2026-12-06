"""Which usage parser reads an agent's output (SY-DEC-029 (6).1).

Parsers are Python entry points of the group `sortyard.usage_parsers`, selected by the agent's
name in the lane's configuration (the provider of its command template: `claude`, `codex`), as
auth providers are (`sortyard.auth.discovery`). An entry point names a class or a factory
called with no argument. An agent with no parser has no usage: that is not an error.
"""

from __future__ import annotations

from collections.abc import Sequence
from importlib import metadata
from pathlib import PurePosixPath

from sortyard.usage.ports import UsageParser

GROUP = "sortyard.usage_parsers"


def parser_for(agent: str) -> UsageParser | None:
    """The parser the entry point named `agent` gives, or None when there is none."""
    found = [point for point in metadata.entry_points(group=GROUP) if point.name == agent]
    if not found:
        return None
    loaded = found[0].load()
    made = loaded() if callable(loaded) else loaded
    if not callable(getattr(made, "parse", None)):
        raise TypeError(f"usage parser {agent!r} has no parse method")
    return made  # type: ignore[no-any-return]


def named_by(argv: Sequence[str]) -> str | None:
    """The agent a command with no provider runs (a lane's `agents` command): the name of its
    program when a parser is named so (`/usr/local/bin/claude` is `claude`), else None."""
    program = PurePosixPath(str(argv[0])).name if argv else ""
    names = {point.name for point in metadata.entry_points(group=GROUP)}
    return program if program in names else None


def model_named_by(argv: Sequence[str]) -> str | None:
    """The model a command with no recorded model selects itself (a lane's `agents` command):
    the value of its last `--model`/`-m` option (`--model X`, `--model=X`, `-m X`), or of a
    Codex `-c model=X` override, else None (the CLI's own default, which its output may name)."""
    parts = [str(part) for part in argv[1:]]
    found: str | None = None
    for index, part in enumerate(parts):
        after = parts[index + 1] if index + 1 < len(parts) else None
        if part in ("--model", "-m") and after is not None:
            found = after
        elif part.startswith("--model="):
            found = part.partition("=")[2]
        elif part in ("-c", "--config") and after is not None and after.startswith("model="):
            found = after.partition("=")[2].strip().strip("\"'")
        elif part.startswith("--config=model="):
            found = part.partition("model=")[2].strip().strip("\"'")
        if part == "--":
            break
    return found or None
