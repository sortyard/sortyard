"""The field-check rule for console views, as one shared check (sy-console-view-delivery's review).

Every value a view shows is a field of its bound read's 200 response schema in spec/openapi.json
(read from the packaged bundle, console/schemas.json, so the API runs it with no checkout):
one the schema declares directly or through any part of an "allOf". The check walks every message
of the view's a2ui list that carries components (createSurface and updateComponents), not only
the first: each "@path" at any depth of any component (headers, empty messages, labels, rows,
data), and the row-relative selectors over a bound list (a Table's column keys and link fields, a
Chart's x and y of each point, a Board's card fields: id, title, state and its group_by field, a
bound Timeline's row fields: title, started_at, ended_at and each field's key).
Every view test uses this one walker, so no two walkers disagree.
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterator
from typing import Any

from sortyard.console import views

VIEWS_DIR = pathlib.Path(__file__).with_name("views")


def board_card_fields() -> list[str]:
    """The fields every card of a bound Board needs: the catalog's BoardItem's required ones."""
    item = views.bundle()["schemas"][views.CATALOG_ID]["$defs"]["BoardItem"]
    return [str(name) for name in item["required"]]


def _document(name: str) -> dict[str, Any]:
    """A spec document by its file name under spec/ (openapi.json or a *.schema.json it
    references), from the packaged bundle (``views.bundle()``'s responses): the API runs this
    check on every saved view, in an image with no spec/ directory."""
    out: dict[str, Any] = views.bundle()["responses"][name]
    return out


def _openapi() -> dict[str, Any]:
    return _document("openapi.json")


def _unescape(seg: str) -> str:
    return seg.replace("~1", "/").replace("~0", "~")


#: A schema node with the document it sits in, so a relative "$ref" resolves against that file.
Node = tuple[dict[str, Any], str]


def _ref_step(schema: dict[str, Any], doc: str) -> Node | None:
    """The schema one "$ref" of this schema names: a fragment in the same document ("#/..."),
    another spec document ("task.schema.json") or a fragment of one
    ("common.schema.json#/$defs/id"); None when the schema has no "$ref"."""
    ref = schema.get("$ref")
    if not isinstance(ref, str):
        return None
    target, _, fragment = ref.partition("#")
    if target:
        doc = str(pathlib.PurePosixPath(doc).parent / target)
    node: Any = _document(doc)
    if fragment:
        if not fragment.startswith("/"):
            raise KeyError(f"{ref} is not a JSON Pointer reference")
        for seg in fragment[1:].split("/"):
            node = node[_unescape(seg)]
    return node, doc


def _deref(schema: dict[str, Any], doc: str = "openapi.json") -> Node:
    """Follow "$ref" to the schema it names, through a chain of them."""
    seen: set[tuple[int, str]] = set()
    node: Node | None = (schema, doc)
    while True:
        assert node is not None
        if (id(node[0]), node[1]) in seen:
            raise KeyError(f"{node[0].get('$ref')} is a reference cycle")
        seen.add((id(node[0]), node[1]))
        nxt = _ref_step(*node)
        if nxt is None:
            return node
        node = nxt


def response_schema(operation_id: str) -> Node:
    """The 200 application/json response schema of a GET operation in spec/openapi.json, with
    the document it sits in."""
    for item in _openapi()["paths"].values():
        for op in item.values():
            if isinstance(op, dict) and op.get("operationId") == operation_id:
                ok = (op.get("responses") or {}).get("200") or {}
                schema = ((ok.get("content") or {}).get("application/json") or {}).get("schema")
                if not isinstance(schema, dict):
                    raise KeyError(f"{operation_id} has no 200 application/json response")
                return _deref(schema)
    raise KeyError(f"no operation {operation_id}")


def _parts(nodes: list[Node]) -> list[Node]:
    """Every declaration that applies to a value these schemas describe: each schema itself, the
    target of its "$ref" (its sibling keywords kept: OpenAPI 3.1 reads both), and every part of
    its "allOf", at any depth, with the document each sits in. A value holds every part, so a
    field any part declares is its field."""
    out: list[Node] = []
    todo = list(nodes)
    while todo:
        node = todo.pop(0)
        if any(node[0] is seen for seen, _ in out):
            continue
        out.append(node)
        target = _ref_step(*node)
        if target is not None:
            todo.append(target)
        todo += [(part, node[1]) for part in node[0].get("allOf") or [] if isinstance(part, dict)]
    return out


def is_list(parts: list[Node]) -> bool:
    """Whether a value these declarations describe is a list: any part says type array."""
    for schema, _ in parts:
        kind = schema.get("type")
        if kind == "array" or (isinstance(kind, list) and "array" in kind):
            return True
    return False


def is_scalar(parts: list[Node]) -> bool:
    """Whether a value these declarations describe can be a scalar (a string, number or boolean):
    no part says it is only a list or an object."""
    for schema, _ in parts:
        kind = schema.get("type")
        kinds = kind if isinstance(kind, list) else [kind] if isinstance(kind, str) else []
        if kinds and not set(kinds) - {"array", "object", "null"}:
            return False
        if not kinds and ("properties" in schema or "items" in schema):
            return False
    return True


def declarations(node: Node, segments: list[str]) -> list[Node]:
    """Every declaration of a path under a response, by its declared properties (array items by
    index), every part of an "allOf" and the target and siblings of every "$ref" included, so two
    parts declaring the same property each add their own child fields. A KeyError names a segment
    the response does not declare. Every segment counts, an empty one ("/throughput//days")
    included: it names a property called "", which no response declares."""
    parts = _parts([node])
    for raw in segments:
        seg = _unescape(raw)
        found: list[Node] = []
        if is_list(parts):
            if not seg.isdigit():
                raise KeyError(f"{seg!r} is not an index of a list")
            found = [(s["items"], d) for s, d in parts if isinstance(s.get("items"), dict)]
            if not found:
                raise KeyError(f"{seg!r} indexes a list whose items no part declares")
            parts = _parts(found)
            continue
        declared: set[str] = set()
        for part, part_doc in parts:
            props = part.get("properties") or {}
            declared |= set(props)
            if seg in props and isinstance(props[seg], dict):
                found.append((props[seg], part_doc))
            # A map: its keys are the names propertyNames allows, each value additionalProperties.
            values = part.get("additionalProperties")
            names = (part.get("propertyNames") or {}).get("enum")
            if isinstance(values, dict) and names is not None:
                declared |= set(names)
                if seg in names:
                    found.append((values, part_doc))
        if not found:
            raise KeyError(f"{seg!r} is not a field of {sorted(declared)}")
        parts = _parts(found)
    return parts


def field(node: Node, segments: list[str]) -> dict[str, Any]:
    """The schema of a path under a response (its first declaration, "$ref" followed); see
    declarations() for every part of it and the KeyError for an undeclared segment."""
    first = declarations(node, segments)[0]
    return _deref(*first)[0]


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
    and updateComponents), in order. Malformed parts (a message, a component list or a component
    that is not what A2UI says) are skipped: views.errors names them."""
    messages = spec.get("a2ui")
    for message in messages if isinstance(messages, (list, tuple)) else ():
        if not isinstance(message, dict):
            continue
        for kind, body in message.items():
            if kind != "version" and isinstance(body, dict):
                components = body.get("components")
                if isinstance(components, (list, tuple)):
                    yield from (c for c in components if isinstance(c, dict))


def _listed(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def unbound_values(spec: dict[str, Any]) -> list[str]:
    """Every value the view spec shows that is not a field of its bound read's 200 response
    schema, as "<component>/<where>: <path>: <why>". Empty when every shown value is a field.

    It runs on any JSON value, a spec views.errors refuses included, so the API names every
    reason at once: a part too malformed to check (a binding that is not {path, operation} as
    strings, a column without a key, a message without a component list) is skipped, never
    raised, as views.errors names it."""
    if not isinstance(spec, dict):
        return []
    bindings = spec.get("bindings")
    by_path = {
        b["path"]: b["operation"]
        for b in (bindings if isinstance(bindings, list) else [])
        if isinstance(b, dict)
        and isinstance(b.get("path"), str)
        and isinstance(b.get("operation"), str)
    }
    problems: list[str] = []

    def check(where: str, pointer: Any, extra: list[str] = ()) -> list[Node] | None:  # type: ignore[assignment]
        if not isinstance(pointer, str) or not pointer.startswith("/"):
            problems.append(f"{where}: {pointer!r}: not a data-model path")
            return None
        shown = "/".join([pointer, *extra])
        # A binding to an operation with no 200 JSON response (a write such as saveView, which
        # views.errors names) puts nothing in the data model, so it shadows no shorter binding
        # to a read: the value is checked against that read, and only a value under no read
        # is reported against the unreadable binding.
        unreadable: str | None = None
        for bound, op in sorted(by_path.items(), key=lambda kv: -len(kv[0])):
            if pointer == bound or pointer.startswith(bound + "/"):
                try:
                    response = response_schema(op)
                except KeyError as e:
                    unreadable = unreadable or f"{where}: {shown}: {op}: {e.args[0]}"
                    continue
                # The pointer's own segments below the binding, empty ones kept (RFC 6901).
                rest = pointer[len(bound) :]
                segments = (rest.split("/")[1:] if rest else []) + list(extra)
                try:
                    return declarations(response, segments)
                except KeyError as e:
                    problems.append(f"{where}: {shown}: {op}: {e.args[0]}")
                    return None
        problems.append(unreadable or f"{where}: {pointer}: under no binding")
        return None

    def check_list(
        where: str,
        pointer: Any,
        selectors: list[tuple[str, Any]],
        nested: bool = False,
        scalar: bool = False,
        lists: frozenset[str] = frozenset(),
    ) -> None:
        """Each selector a row field of the list at pointer. nested: a "/" key the row does not
        hold names a nested field, read as the console's `own` reads it: each
        step an own field of an object, never an index into a list. scalar: the field must be
        one the console shows as a value (not a list or object, which it shows 'not recorded'),
        except the selectors in lists (where they sit), which the console shows joined as a list."""
        rows = check(where, pointer)
        if rows is None:
            return
        if not is_list(rows):
            problems.append(f"{where}: {pointer}: is not a list")
            return
        for sel_where, sel in selectors:
            key = str(sel)
            held = len(problems)
            found = check(sel_where, pointer, ["0", key])
            if found is None and nested and "/" in key:
                # A key the row does not hold that has "/" in it is a nested field ("counts/queue":
                # the row's counts object's queue), as the console's Table and Timeline read it.
                del problems[held:]
                steps = key.split("/")
                for i in range(1, len(steps)):
                    above = check(sel_where, pointer, ["0", *steps[:i]])
                    if above is None or is_list(above):
                        if above is not None:
                            problems.append(
                                f"{sel_where}: {key}: {'/'.join(steps[:i])} is a list; a "
                                "nested row field is read through objects only"
                            )
                        break
                else:
                    found = check(sel_where, pointer, ["0", *steps])
            if found is not None and scalar and sel_where not in lists and not is_scalar(found):
                problems.append(f"{sel_where}: {key}: is a list or object, not a shown value")

    for c in view_components(spec):
        cid = c.get("id", "?")
        for where, pointer in _path_bindings(c, cid):
            check(where, pointer)
        if c.get("component") == "Table" and isinstance(c.get("rows"), dict):
            sels = [
                (f"{cid}/{name}/{i}/{key}", entry[key])
                for name, key in (("columns", "key"), ("linkFields", "field"))
                for i, entry in enumerate(_listed(c.get(name)))
                if isinstance(entry, dict) and isinstance(entry.get(key), str)
            ]
            check_list(f"{cid}/rows", c["rows"].get("@path"), sels, nested=True)
        elif c.get("component") == "Timeline" and isinstance(c.get("rows"), dict):
            # A bound Timeline reads each entry's title, times and labelled fields from the row
            # fields `row` names, a "/" key as a nested field, as a Table's column keys.
            named = c.get("row")
            row: dict[str, Any] = named if isinstance(named, dict) else {}
            sels = [
                (f"{cid}/row/{name}", row[name])
                for name in ("title", "started_at", "ended_at")
                if isinstance(row.get(name), str)
            ]
            sels += [
                (f"{cid}/row/fields/{i}/key", entry["key"])
                for i, entry in enumerate(_listed(row.get("fields")))
                if isinstance(entry, dict) and isinstance(entry.get("key"), str)
            ]
            # A field of kind list is shown joined: it may be a list (of scalars).
            listed = frozenset(
                f"{cid}/row/fields/{i}/key"
                for i, entry in enumerate(_listed(row.get("fields")))
                if isinstance(entry, dict) and entry.get("kind") == "list"
            )
            check_list(
                f"{cid}/rows", c["rows"].get("@path"), sels, nested=True, scalar=True, lists=listed
            )
        elif c.get("component") == "Chart" and isinstance(c.get("data"), dict):
            sels = [
                (f"{cid}/{axis}", c[axis]) for axis in ("x", "y") if isinstance(c.get(axis), str)
            ]
            check_list(f"{cid}/data", c["data"].get("@path"), sels)
        elif c.get("component") == "Board":
            # A card is an item as the API lists it: the catalog's BoardItem requires id, title
            # and state, and the Board groups its cards by group_by's field.
            group = c.get("group_by")
            fields = board_card_fields()
            fields += [group] if isinstance(group, str) and group not in fields else []
            # An `also` that names an owner reads each card's owner.
            also = [
                entry
                for column in _listed(c.get("columns"))
                if isinstance(column, dict)
                for entry in _listed(column.get("also"))
                if isinstance(entry, dict)
            ]
            fields += ["owner"] if any("owner" in entry for entry in also) else []
            # Each bound list on its own: `items` may be literal cards beside a bound `more`.
            lists = [("items", c.get("items"))]
            lists += [(f"more/{i}", more) for i, more in enumerate(_listed(c.get("more")))]
            for where, bound in lists:
                if isinstance(bound, dict):
                    sels = [(f"{cid}/{where}/{name}", name) for name in fields]
                    check_list(f"{cid}/{where}", bound.get("@path"), sels)
    return problems


def check_bound_fields(spec: dict[str, Any]) -> None:
    """Raise an AssertionError naming each component and path the field-check rule refuses."""
    problems = unbound_values(spec)
    if problems:
        raise AssertionError("values not fields of their bound read:\n" + "\n".join(problems))


def builtin_view_files() -> list[pathlib.Path]:
    """Every built-in view file, so a view added later is checked without new test code."""
    return sorted(VIEWS_DIR.glob("*.json"))
