"""Writes console/src/views/get-operations.json: operationId to path template for every GET of
the API's executable registry (``sortyard.api.permissions.OPERATIONS``) a viewer may call. That
registry is the one the server's saved-view validator holds each binding to
(``sortyard.console.views``), so the console reads through no operation a stored view could not
name. Admin- or operator-only GETs (the sign-in polls, which write sign-in state) are left out,
as are the streams (``permissions.STREAMING``), which a binding cannot read as JSON.
Beside it, console/src/views/builtin-routes.json: id to route of every view Sortyard ships
(``views.builtin_views``), so the console knows such an address as a view's for a role the API
refuses the list of views.
``--check`` exits 1 when a file differs; tests/test_console_view_operations.py runs the same
comparison.
"""

from __future__ import annotations

import json
import pathlib
import sys

from sortyard.api import permissions
from sortyard.console import views

VIEWS = pathlib.Path(__file__).resolve().parents[1] / "src" / "views"


def get_operations() -> dict[str, str]:
    return {
        name: op.path
        for name, op in sorted(permissions.OPERATIONS.items())
        if op.method == "GET" and "viewer" in op.roles and name not in permissions.STREAMING
    }


def builtin_routes() -> dict[str, str]:
    return {name: view["spec"]["route"] for name, view in sorted(views.builtin_views().items())}


def render() -> dict[str, str]:
    """Each generated file's text, by name."""
    return {
        name: json.dumps(doc, indent=1) + "\n"
        for name, doc in (
            ("get-operations.json", get_operations()),
            ("builtin-routes.json", builtin_routes()),
        )
    }


def main(argv: list[str]) -> int:
    differs = False
    for name, text in render().items():
        target = VIEWS / name
        if "--check" not in argv:
            target.write_text(text, encoding="utf-8")
        elif not target.exists() or target.read_text(encoding="utf-8") != text:
            differs = True
            print(
                f"console/src/views/{name} differs from the server's: "
                "run python console/scripts/operations.py",
                file=sys.stderr,
            )
    return 1 if differs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
