"""Acceptance: provider kinds (component 10), the one map and the kernel's configuration check.

- CASE 1. sortyard.providers gives claude (subscription, byos/claude) and (api-key,
  byok/anthropic), codex (subscription, byos/codex) and (api-key, byok/openai);
  credential_precedence.STORE_KIND and the worker's model credential families are read from it.
- CASE 2. A template named claude listing byos/codex is refused at start, naming
  providers.claude and byos/codex; codex listing both of its kinds loads; a template of another
  name listing byok/openai loads as today.
"""

from __future__ import annotations

from typing import Any

import pytest

from sortyard import credential_precedence as cp
from sortyard import providers
from sortyard.kernel.capabilities import KINDS
from sortyard.kernel.preflight import Preflight, ProbeResult, TaskNeeds
from sortyard.lane import worker
from sortyard.services.kernel import SettingsError, worker_config
from tests.gap_registry import InMemoryGapRegistry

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


# --- Review finding 1 of sy-provider-kinds (run 14): the worker-image probe and lane literals --
#
# - CASE 1. A byos/claude lane whose command names $(OPENAI_BASE_URL) and which sets
#   OPENAI_BASE_URL as a lane literal: the worker-image probe passes, and no capability gap is
#   opened.
# - CASE 2. The same lane assembling a byok work Job where the literal is emitted: manifest
#   still raises 'the worker command names the lane variable'.
# - CASE 3. An escaped $$(OPENAI_BASE_URL) passes both.

NAMING = ("sh", "-c", "worker $(OPENAI_BASE_URL)")
ESCAPED = ("sh", "-c", "worker $$(OPENAI_BASE_URL)")
GATEWAY = "https://gateway.example/v1"
WORK_AGENTS = {"build": ["a"], "fix": ["a"], "review": ["a"]}


def _literal_lane() -> Any:
    from sortyard.kernel import capabilities

    return capabilities.load(
        capabilities.example_text() + f'\n[env]\nOPENAI_BASE_URL = "{GATEWAY}"\n'
    )


def _on(slot: str, file: str) -> dict[str, Any]:
    """A choice as the pool or a resolved run gives it: the stored credential's slot."""
    return {"credential": {"slot": slot, "ref": "7", "file": file}}


def _preflight(command: tuple[str, ...]) -> tuple[Any, InMemoryGapRegistry]:
    """The capability-checker on the lane's worker-image need, with the worker's own probe."""
    config = worker.WorkerConfig(agents=WORK_AGENTS, command=command)
    made = worker.probes(None, config)  # type: ignore[arg-type]
    every = {
        **dict.fromkeys(KINDS, lambda need, lane: ProbeResult(True, "ok")),
        "worker-image": made["worker-image"],
    }
    lane = _literal_lane()
    gaps = InMemoryGapRegistry()
    checker = Preflight(
        lookup=lambda tenant, item: TaskNeeds(lane, ("worker-image",)), probes=every, gaps=gaps
    )
    call = {
        "item": "ITEM-1",
        "tenant": "acme",
        "state": "preflight",
        "owner": "executor",
        "dispatch": 2,
        "attempt": 1,
        "cause": "outcome",
        "action": None,
        "detail": {},
    }
    return checker.check(call), gaps


def _work_job(command: tuple[str, ...], chosen: dict[str, Any]) -> Any:
    config = worker.WorkerConfig(agents=WORK_AGENTS, command=command)
    lane = _literal_lane()
    return worker.manifest("sy-x-1", lane, config, 600, chosen=chosen, clean=lambda s, k: True)


def test_case_1_the_worker_image_probe_passes_a_lane_whose_command_names_its_literal() -> None:
    checked, gaps = _preflight(NAMING)
    assert checked["outcome"] == "ready", checked
    assert gaps.all() == ()
    # The byos/claude work Job leaves the endpoint literal off, so it assembles.
    assert _work_job(NAMING, _on("byos/claude/team", "CLAUDE_CODE_OAUTH_TOKEN"))


def test_case_2_a_byok_work_job_that_emits_the_literal_is_still_refused() -> None:
    with pytest.raises(ValueError, match=r"the worker command names the lane variable"):
        _work_job(NAMING, _on("byok/openai/team", "OPENAI_API_KEY"))


def test_case_3_an_escaped_name_passes_the_probe_and_the_work_job() -> None:
    checked, gaps = _preflight(ESCAPED)
    assert checked["outcome"] == "ready", checked
    assert gaps.all() == ()
    job = _work_job(ESCAPED, _on("byok/openai/team", "OPENAI_API_KEY"))
    pod = job["spec"]["template"]["spec"]
    (agent,) = [c for c in pod["containers"] if c["name"] == "agent"]
    assert {"name": "OPENAI_BASE_URL", "value": GATEWAY} in agent["env"]
