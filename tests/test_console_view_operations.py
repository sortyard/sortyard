"""The console's binding allowlist (console/src/views/get-operations.json) is exactly the
viewer GETs of the server's executable registry, the one the saved-view validator checks
bindings against."""

from __future__ import annotations

import importlib.util
import json
import pathlib
from types import ModuleType

from sortyard.api import permissions
from sortyard.console import views

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _script() -> ModuleType:
    script = ROOT / "console/scripts/operations.py"
    spec = importlib.util.spec_from_file_location("console_operations", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_allowlist_file_is_generated_from_the_registry() -> None:
    assert _script().main(["--check"]) == 0


def test_every_allowed_operation_is_one_the_view_validator_accepts() -> None:
    allowed = json.loads((ROOT / "console/src/views/get-operations.json").read_text())
    for name, path in allowed.items():
        op = permissions.OPERATIONS[name]
        assert (op.method, op.path) == ("GET", path)
        assert "viewer" in op.roles
        params = {k: "x" for k in views._path_params(op)}
        binding = {"path": "/d", "operation": name, "params": params}
        assert views._binding_errors(0, binding, set()) == [], name


def test_an_operation_the_registry_does_not_route_is_not_allowed() -> None:
    allowed = json.loads((ROOT / "console/src/views/get-operations.json").read_text())
    assert "getProject" not in allowed
