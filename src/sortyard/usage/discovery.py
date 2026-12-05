"""Which usage parser reads an agent's output (SY-DEC-029 (6).1).

Parsers are Python entry points of the group `sortyard.usage_parsers`, selected by the agent's
name in the lane's configuration (the provider of its command template: `claude`, `codex`), as
auth providers are (`sortyard.auth.discovery`). An entry point names a class or a factory
called with no argument. An agent with no parser has no usage: that is not an error.
"""

from __future__ import annotations

from importlib import metadata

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
