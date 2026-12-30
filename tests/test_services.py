"""Acceptance: the §4 services are separate entry points of one Python package (SY-DEC-001).

The conductor's entry point was removed with the shadow conductor (SY-DEC-027)."""

from __future__ import annotations

import importlib
import json
import pathlib
import tomllib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Service name -> console script -> module under sortyard.services.
SERVICE_MODULES = {
    "api": "api",
    "context-assembler": "context_assembler",
    "eval-runner": "eval_runner",
    "sensor-runner": "sensor_runner",
    "integrator": "integrator",
}


def scripts() -> dict[str, str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    result: dict[str, str] = project["scripts"]
    return result


def test_each_service_is_a_console_script_of_the_one_package() -> None:
    expected = {
        f"sortyard-{name}": f"sortyard.services.{module}:main"
        for name, module in SERVICE_MODULES.items()
    }
    assert {k: v for k, v in scripts().items() if k in expected} == expected


def test_registry_names_exactly_the_services() -> None:
    from sortyard.services import SERVICES

    assert set(SERVICES) == set(SERVICE_MODULES)
    for name, module in SERVICE_MODULES.items():
        assert SERVICES[name] == f"sortyard.services.{module}"


@pytest.mark.parametrize("name", sorted(SERVICE_MODULES))
def test_entry_point_resolves_to_a_callable_main(name: str) -> None:
    target = scripts()[f"sortyard-{name}"]
    module_name, _, attr = target.partition(":")
    main = getattr(importlib.import_module(module_name), attr)
    assert callable(main)


# The API and the Eval Runner (sy-eval-runner-v2) have work loops of their own; the rest are
# still stubs.
@pytest.mark.parametrize("name", sorted(set(SERVICE_MODULES) - {"api", "eval-runner"}))
def test_stub_service_runs_one_cycle_and_exits_cleanly(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    module = importlib.import_module(f"sortyard.services.{SERVICE_MODULES[name]}")
    with caplog.at_level("INFO"):
        assert module.main(["--once"]) == 0
    assert f"{name}: stub service started" in caplog.text


@pytest.mark.parametrize(
    ("status", "outage"),
    [("operational", False), ("degraded_performance", False), ("partial_outage", True)],
)
def test_only_a_real_outage_of_actions_counts_as_one(
    tmp_path: pathlib.Path, status: str, outage: bool
) -> None:
    from sortyard.services.ci_status import github_actions_outage

    page = tmp_path / "components.json"
    page.write_text(json.dumps({"components": [{"name": "Actions", "status": status}]}))
    assert github_actions_outage(page.as_uri()) is outage
