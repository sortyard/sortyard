"""Writes console/src/views/get-operations.json: operationId to path template for every GET of
the API's executable registry (``sortyard.api.permissions.OPERATIONS``) a viewer may call. That
registry is the one the server's saved-view validator holds each binding to
(``sortyard.console.views``), so the console reads through no operation a stored view could not
name. Admin- or operator-only GETs (the sign-in polls, which write sign-in state) are left out,
as are the streams (``permissions.STREAMING``), which a binding cannot read as JSON.
``--check`` exits 1 when the file differs; tests/test_console_view_operations.py runs the same
comparison.
"""

from __future__ import annotations

import json
import pathlib
import sys

from sortyard.api import permissions

TARGET = pathlib.Path(__file__).resolve().parents[1] / "src" / "views" / "get-operations.json"


def get_operations() -> dict[str, str]:
    return {
        name: op.path
        for name, op in sorted(permissions.OPERATIONS.items())
        if op.method == "GET" and "viewer" in op.roles and name not in permissions.STREAMING
    }


def render() -> str:
    return json.dumps(get_operations(), indent=1) + "\n"


def main(argv: list[str]) -> int:
    text = render()
    if "--check" in argv:
        if TARGET.read_text(encoding="utf-8") != text:
            print(
                "console/src/views/get-operations.json differs from permissions.OPERATIONS: "
                "run python console/scripts/operations.py",
                file=sys.stderr,
            )
            return 1
        return 0
    TARGET.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
