"""The field-check rule for console views, as one shared check (sy-console-view-delivery's review).

Every value a view shows is a field of its bound read's 200 response schema in spec/openapi.json.
The check walks every updateComponents message of the view's a2ui list, not only the first:
each "@path" at any depth of any component (headers, empty messages, labels, rows, data), and
the row-relative selectors over a bound list (a Table's column keys and link fields, a Chart's x
and y of each point). Every view test uses this one walker, so no two walkers disagree.
"""

from __future__ import annotations

import functools
import json
import pathlib
from collections.abc import Iterator
from typing import Any

from sortyard.console.views import SPEC

VIEWS_DIR = pathlib.Path(__file__).with_name("views")


@functools.cache
def _openapi() -> dict[str, Any]:
    """spec/openapi.json, read when first needed (a checkout's: the check is run by its tests)."""
    out: dict[str, Any] = json.loads((SPEC / "openapi.json").read_text())
    return out


def _deref(schema: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    while isinstance(ref, str) and ref.startswith("#/"):
        node: Any = _openapi()
        for seg in ref[2:].split("/"):
            node = node[seg.replace("~1", "/").replace("~0", "~")]
        schema, ref = node, node.get("$ref")
    return schema


def response_schema(operation_id: str) -> dict[str, Any]:
    """The 200 application/json response schema of a GET operation in spec/openapi.json."""
    for item in _openapi()["paths"].values():
        for op in item.values():
            if isinstance(op, dict) and op.get("operationId") == operation_id:
                schema = op["responses"]["200"]["content"]["application/json"]["schema"]
                return _deref(schema)
    raise KeyError(f"no operation {operation_id}")


def field(schema: dict[str, Any], segments: list[str]) -> dict[str, Any]:
    """The schema of a path under a response, by its declared properties (array items by index);
    a KeyError names a segment the response does not declare."""
    for raw in segments:
        seg = raw.replace("~1", "/").replace("~0", "~")
        schema = _deref(schema)
        if schema.get("type") == "array":
            if not seg.isdigit():
                raise KeyError(f"{seg} is not an index of a list")
            schema = schema["items"]
        else:
            props = schema.get("properties") or {}
            if seg in props:
                schema = props[seg]
                continue
            # A map: its keys are the names propertyNames allows, each value additionalProperties.
            values = schema.get("additionalProperties")
            names = (schema.get("propertyNames") or {}).get("enum")
            if isinstance(values, dict) and names is not None and seg in names:
                schema = values
                continue
            raise KeyError(f"{seg} is not a field of {sorted(props) or names or []}")
    return _deref(schema)


def _path_bindings(value: Any, where: str) -> Iterator[tuple[str, Any]]:
    """Every {"@path": ...} at any depth of a component: (where it sits, the pointer)."""
    if isinstance(value, dict):
        if "@path" in value:
            yield where, value["@path"]
        for k, v in value.items():
            if k != "@path":
                yield from _path_bindings(v, f"{where}/{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _path_bindings(v, f"{where}/{i}")


def view_components(spec: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Every component of every updateComponents message of a view spec, in order."""
    for message in spec.get("a2ui", []):
        body = message.get("updateComponents") if isinstance(message, dict) else None
        if isinstance(body, dict):
            yield from body.get("components", [])


def unbound_values(spec: dict[str, Any]) -> list[str]:
    """Every value the view spec shows that is not a field of its bound read's 200 response
    schema, as "<component>/<where>: <path>: <why>". Empty when every shown value is a field."""
    by_path = {b["path"]: b["operation"] for b in spec.get("bindings", [])}
    problems: list[str] = []

    def check(where: str, pointer: Any, extra: list[str] = ()) -> dict[str, Any] | None:  # type: ignore[assignment]
        if not isinstance(pointer, str) or not pointer.startswith("/"):
            problems.append(f"{where}: {pointer!r}: not a data-model path")
            return None
        for bound, op in sorted(by_path.items(), key=lambda kv: -len(kv[0])):
            if pointer == bound or pointer.startswith(bound + "/"):
                segments = [s for s in pointer[len(bound) :].split("/") if s] + list(extra)
                try:
                    return field(response_schema(op), segments)
                except KeyError as e:
                    shown = "/".join([pointer.rstrip("/"), *extra])
                    problems.append(f"{where}: {shown}: {op}: {e.args[0]}")
                    return None
        problems.append(f"{where}: {pointer}: under no binding")
        return None

    def check_list(where: str, pointer: Any, selectors: list[tuple[str, Any]]) -> None:
        rows = check(where, pointer)
        if rows is None:
            return
        if rows.get("type") != "array":
            problems.append(f"{where}: {pointer}: is not a list")
            return
        for sel_where, sel in selectors:
            check(sel_where, pointer, ["0", str(sel)])

    for c in view_components(spec):
        cid = c.get("id", "?")
        for where, pointer in _path_bindings(c, cid):
            check(where, pointer)
        if c.get("component") == "Table" and isinstance(c.get("rows"), dict):
            sels = [(f"{cid}/columns/{i}/key", col["key"]) for i, col in enumerate(c["columns"])]
            sels += [
                (f"{cid}/linkFields/{i}/field", f["field"])
                for i, f in enumerate(c.get("linkFields", []))
            ]
            check_list(f"{cid}/rows", c["rows"].get("@path"), sels)
        elif c.get("component") == "Chart" and isinstance(c.get("data"), dict):
            sels = [(f"{cid}/{axis}", c[axis]) for axis in ("x", "y") if axis in c]
            check_list(f"{cid}/data", c["data"].get("@path"), sels)
    return problems


def check_bound_fields(spec: dict[str, Any]) -> None:
    """Raise an AssertionError naming each component and path the field-check rule refuses."""
    problems = unbound_values(spec)
    if problems:
        raise AssertionError("values not fields of their bound read:\n" + "\n".join(problems))


def builtin_view_files() -> list[pathlib.Path]:
    """Every built-in view file, so a view added later is checked without new test code."""
    return sorted(VIEWS_DIR.glob("*.json"))
