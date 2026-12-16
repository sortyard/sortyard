"""Acceptance: provider kinds (component 10), the one map and the kernel's configuration check.

- CASE 1. sortyard.providers gives claude (subscription, byos/claude) and (api-key,
  byok/anthropic), codex (subscription, byos/codex) and (api-key, byok/openai);
  credential_precedence.STORE_KIND and the worker's model credential families are read from it.
- CASE 2. A template named claude listing byos/codex is refused at start, naming
  providers.claude and byos/codex; codex listing both of its kinds loads; a template of another
  name listing byok/openai loads as today.
"""

from __future__ import annotations

import pytest

from sortyard import credential_precedence as cp
from sortyard import providers
from sortyard.lane import worker
from sortyard.services.kernel import SettingsError, worker_config

AGENTS = '[agents]\nbuild = ["a"]\nfix = ["a"]\nreview = ["a"]\n'
CODEX_PATH = 'credential-paths = { "byos/codex" = "/home/worker/.codex/auth.json" }\n'


def test_the_one_map_holds_each_harness_pairs_in_order() -> None:
    assert providers.KINDS == {
        "claude": (("subscription", "byos/claude"), ("api-key", "byok/anthropic")),
        "codex": (("subscription", "byos/codex"), ("api-key", "byok/openai")),
    }
    assert providers.kinds_of("codex") == [
        {"provider_kind": "subscription", "store_kind": "byos/codex"},
        {"provider_kind": "api-key", "store_kind": "byok/openai"},
    ]
    assert providers.kinds_of(None) == []


def test_store_kind_and_the_worker_families_are_read_from_the_map() -> None:
    assert cp.STORE_KIND == {
        ("claude", cp.SUBSCRIPTION): "byos/claude",
        ("claude", cp.KEY): "byok/anthropic",
        ("codex", cp.SUBSCRIPTION): "byos/codex",
        ("codex", cp.KEY): "byok/openai",
    }
    from_map = {
        (h, {"subscription": cp.SUBSCRIPTION, "api-key": cp.KEY}[k]): s
        for h, pairs in providers.KINDS.items()
        for k, s in pairs
    }
    assert from_map == cp.STORE_KIND
    families = [family for family, _ in worker.MODEL_CREDENTIALS]
    assert families == [frozenset(providers.store_kinds(h)) for h in ("claude", "codex")]


def test_a_claude_template_on_a_codex_kind_is_refused_at_start() -> None:
    text = AGENTS + '[providers.claude]\nargv = ["c"]\ncredentials = ["byos/codex"]\n' + CODEX_PATH
    with pytest.raises(SettingsError, match=r"providers\.claude: credential kind byos/codex"):
        worker_config(text)
    with pytest.raises(SettingsError, match=r"providers\.codex: credential kind byok/anthropic"):
        worker_config(
            AGENTS + '[providers.codex]\nargv = ["c"]\ncredentials = ["byok/anthropic"]\n'
        )


def test_codex_on_both_its_kinds_and_another_name_load_as_today() -> None:
    both = '[providers.codex]\nargv = ["c"]\ncredentials = ["byos/codex", "byok/openai"]\n'
    config = worker_config(AGENTS + both + CODEX_PATH)
    assert config.providers["codex"].credentials == ["byos/codex", "byok/openai"]
    other = '[providers.other]\nargv = ["o"]\ncredentials = ["byok/openai"]\n'
    assert worker_config(AGENTS + other).providers["other"].credentials == ["byok/openai"]
    claude = '[providers.claude]\nargv = ["c"]\ncredentials = ["byos/claude", "byok/anthropic"]\n'
    assert worker_config(AGENTS + claude).providers["claude"].credentials == [
        "byos/claude",
        "byok/anthropic",
    ]


def test_a_worker_command_naming_a_lane_setting_loads() -> None:
    # No lane is known at start: a command is refused only where a Job's agent would get a
    # lane literal Kubernetes substitutes into it (sortyard.lane.worker.manifest).
    text = 'command = ["sh", "-c", "w $(OPENAI_BASE_URL)"]\n' + AGENTS
    assert list(worker_config(text).command) == ["sh", "-c", "w $(OPENAI_BASE_URL)"]
