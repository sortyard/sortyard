"""The field-check rule for console views, as one shared check (sy-console-view-delivery's review).

Every value a view shows is a field of its bound read's 200 response schema in spec/openapi.json:
one the schema declares directly or through any part of an "allOf". The check walks every message
of the view's a2ui list that carries components (createSurface and updateComponents), not only
the first: each "@path" at any depth of any component (headers, empty messages, labels, rows,
data), and the row-relative selectors over a bound list (a Table's column keys and link fields, a
Chart's x and y of each point). Every view test uses this one walker, so no two walkers disagree.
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
def _document(name: str) -> dict[str, Any]:
    """A spec document by its file name under spec/ (openapi.json or a *.schema.json it
    references), read when first needed (a checkout's: the check is run by its tests)."""
    out: dict[str, Any] = json.loads((SPEC / name).read_text())
    return out


def _openapi() -> dict[str, Any]:
    return _document("openapi.json")


def _unescape(seg: str) -> str:
    return seg.replace("~1", "/").replace("~0", "~")


#: A schema node with the document it sits in, so a relative "$ref" resolves against that file.
Node = tuple[dict[str, Any], str]


def _deref(schema: dict[str, Any], doc: str = "openapi.json") -> Node:
    """Follow "$ref" to the schema it names: a fragment in the same document ("#/..."), another
    spec document ("task.schema.json") or a fragment of one ("common.schema.json#/$defs/id")."""
    seen: set[tuple[str, str]] = set()
    ref = schema.get("$ref")
    while isinstance(ref, str):
        target, _, fragment = ref.partition("#")
        if target:
            name = pathlib.PurePosixPath(doc).parent / target
            doc = str(name)
        if (doc, fragment) in seen:
            raise KeyError(f"{ref} is a reference cycle")
        seen.add((doc, fragment))
        node: Any = _document(doc)
        if fragment:
            if not fragment.startswith("/"):
                raise KeyError(f"{ref} is not a JSON Pointer reference")
            for seg in fragment[1:].split("/"):
                node = node[_unescape(seg)]
        schema, ref = node, node.get("$ref")
    return schema, doc


def response_schema(operation_id: str) -> Node:
    """The 200 application/json response schema of a GET operation in spec/openapi.json, with
    the document it sits in."""
    for item in _openapi()["paths"].values():
        for op in item.values():
            if isinstance(op, dict) and op.get("operationId") == operation_id:
                schema = op["responses"]["200"]["content"]["application/json"]["schema"]
                return _deref(schema)
    raise KeyError(f"no operation {operation_id}")


def _parts(schema: dict[str, Any], doc: str) -> list[Node]:
    """The schema and every part of its "allOf" (at any depth, each "$ref" followed), with the
    document each sits in: a value holds every part, so a field any part declares is its field."""
    out: list[Node] = []
    todo = [(schema, doc)]
    while todo:
        node = _deref(*todo.pop(0))
        if any(node[0] is seen for seen, _ in out):
            continue
        out.append(node)
        todo += [(part, node[1]) for part in node[0].get("allOf") or [] if isinstance(part, dict)]
    return out


def field(node: Node, segments: list[str]) -> dict[str, Any]:
    """The schema of a path under a response, by its declared properties (array items by index),
    those of every part of an "allOf" included; a KeyError names a segment the response does not
    declare. Every segment counts, an empty one ("/throughput//days") included: it names a
    property called "", which no response declares."""
    schema, doc = node
    for raw in segments:
        seg = _unescape(raw)
        parts = _parts(schema, doc)
        lists = [(s, d) for s, d in parts if s.get("type") == "array" and "items" in s]
        if lists:
            if not seg.isdigit():
                raise KeyError(f"{seg!r} is not an index of a list")
            schema, doc = lists[0][0]["items"], lists[0][1]
            continue
        found: Node | None = None
        declared: set[str] = set()
        for part, part_doc in parts:
            props = part.get("properties") or {}
            declared |= set(props)
            if seg in props:
                found = (props[seg], part_doc)
                break
            # A map: its keys are the names propertyNames allows, each value additionalProperties.
            values = part.get("additionalProperties")
            names = (part.get("propertyNames") or {}).get("enum")
            if isinstance(values, dict) and names is not None:
                declared |= set(names)
                if seg in names:
                    found = (values, part_doc)
                    break
        if found is None:
            raise KeyError(f"{seg!r} is not a field of {sorted(declared)}")
        schema, doc = found
    return _deref(schema, doc)[0]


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
    """Every component of every message of a view spec that carries components (createSurface
    and updateComponents), in order."""
    for message in spec.get("a2ui", []):
        if not isinstance(message, dict):
            continue
        for kind, body in message.items():
            if kind != "version" and isinstance(body, dict):
                yield from body.get("components") or []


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
                # The pointer's own segments below the binding, empty ones kept (RFC 6901).
                rest = pointer[len(bound) :]
                segments = (rest.split("/")[1:] if rest else []) + list(extra)
                try:
                    return field(response_schema(op), segments)
                except KeyError as e:
                    shown = "/".join([pointer, *extra])
                    problems.append(f"{where}: {shown}: {op}: {e.args[0]}")
                    return None
        problems.append(f"{where}: {pointer}: under no binding")
        return None

    def check_list(
        where: str, pointer: Any, selectors: list[tuple[str, Any]], nested: bool = False
    ) -> None:
        rows = check(where, pointer)
        if rows is None:
            return
        if rows.get("type") != "array":
            problems.append(f"{where}: {pointer}: is not a list")
            return
        for sel_where, sel in selectors:
            key = str(sel)
            if nested and "/" in key:
                # A Table reads a key the row does not hold that has "/" in it as a nested field
                # ("counts/queue": the row's counts object's queue), as the console's Table does.
                held = len(problems)
                if check(sel_where, pointer, ["0", key]) is None:
                    del problems[held:]
                    check(sel_where, pointer, ["0", *key.split("/")])
                continue
            check(sel_where, pointer, ["0", key])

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
            check_list(f"{cid}/rows", c["rows"].get("@path"), sels, nested=True)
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
