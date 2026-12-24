"""The console's binding allowlist (console/src/views/get-operations.json) is exactly the
viewer GETs of the server's executable registry, the one the saved-view validator checks
bindings against."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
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


# CASE 7 (sy-user-views): the API runs the field check on every saved view, in an image with no
# checkout, so the response schemas it reads ship with the package.
_NO_SPEC = """
import json, pathlib, sys
spec = str(pathlib.Path(sys.argv[1]).resolve())
def refuse(event, args):
    if event == "open" and isinstance(args[0], (str, bytes, pathlib.Path)):
        if str(pathlib.Path(str(args[0])).resolve()).startswith(spec):
            raise PermissionError(f"read from spec/: {args[0]}")
sys.addaudithook(refuse)
from sortyard.console import view_fields
good, bad = json.loads(sys.argv[2]), json.loads(sys.argv[3])
print(json.dumps([view_fields.unbound_values(good), view_fields.unbound_values(bad)]))
"""


def test_case_7_the_field_check_runs_from_the_packaged_schemas(tmp_path: pathlib.Path) -> None:
    """With every read of the repository's spec/ refused, unbound_values still checks a view:
    the reader takes the response schemas from the packaged bundle (console/schemas.json)."""
    good = views.builtin_views()["requests"]["spec"]
    bad = json.loads(json.dumps(good))
    table = next(
        c
        for m in bad["a2ui"]
        for body in m.values()
        if isinstance(body, dict)
        for c in body.get("components") or []
        if c.get("component") == "Table"
    )
    table["columns"].append({"key": "not_a_field", "header": "x", "kind": "text"})
    out = subprocess.run(
        [sys.executable, "-c", _NO_SPEC, str(ROOT / "spec"), json.dumps(good), json.dumps(bad)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    good_problems, bad_problems = json.loads(out.stdout)
    assert good_problems == []
    assert len(bad_problems) == 1 and "not_a_field" in bad_problems[0], bad_problems
    assert "responses" in views.bundle()
