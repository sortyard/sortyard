"""Acceptance (SY-DEC-029 (6).1, build entry 1): no core module imports an agent CLI.

Core reaches an agent's usage only through the `UsageParser` port, with parsers found by entry
point (`sortyard.usage_parsers`); the built-in parsers read the text the CLI printed. So no
Python file under `src/sortyard` imports an agent CLI's or a model provider's SDK, the
project's runtime dependencies name none, and no module outside `sortyard.usage.parsers`
imports a parser: core selects one by name.
"""

from __future__ import annotations

import ast
import pathlib
import re
import tomllib

from tests.test_engine_boundary import imported_modules

ROOT = pathlib.Path(__file__).resolve().parent.parent
CORE = ROOT / "src" / "sortyard"
PARSERS = CORE / "usage" / "parsers"
# Top-level import names of agent CLIs' and model providers' Python packages.
AGENT_SDKS = frozenset(
    {
        "anthropic",
        "claude_agent_sdk",
        "claude_code_sdk",
        "codex",
        "codex_sdk",
        "openai",
        "openai_agents",
        "agents",
        "google",
        "litellm",
        "mistralai",
        "cohere",
    }
)
AGENT_DISTRIBUTIONS = frozenset(
    {
        "anthropic",
        "claude-agent-sdk",
        "claude-code-sdk",
        "openai",
        "openai-agents",
        "openai-codex",
        "google-genai",
        "litellm",
        "mistralai",
        "cohere",
    }
)


def core_files() -> list[pathlib.Path]:
    return sorted(CORE.rglob("*.py"))


def test_no_core_module_imports_an_agent_cli_or_provider_sdk() -> None:
    found = {
        str(path.relative_to(ROOT)): sorted(imported_modules(path.read_text()) & AGENT_SDKS)
        for path in core_files()
    }
    assert {path: names for path, names in found.items() if names} == {}


def test_no_runtime_dependency_is_an_agent_sdk() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    dependencies = project["dependencies"]
    names = {re.split(r"[\s\[<>=!~;]", dep, maxsplit=1)[0].lower() for dep in dependencies}
    assert names & AGENT_DISTRIBUTIONS == set()


def test_core_reaches_a_parser_only_by_entry_point() -> None:
    """Outside `sortyard.usage.parsers`, no module names a parser module."""
    named: dict[str, list[str]] = {}
    for path in core_files():
        if PARSERS in path.parents:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            module = None
            if isinstance(node, ast.ImportFrom) and node.module:
                module = node.module
            elif isinstance(node, ast.Import):
                module = ",".join(alias.name for alias in node.names)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                module = node.value if node.value.startswith("sortyard.usage.parsers") else None
            if module and "sortyard.usage.parsers" in module:
                named.setdefault(str(path.relative_to(ROOT)), []).append(module)
    assert named == {}
    points = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]
    assert set(points["sortyard.usage_parsers"]) == {"claude", "codex"}
